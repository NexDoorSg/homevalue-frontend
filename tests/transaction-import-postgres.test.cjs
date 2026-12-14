/* eslint-disable @typescript-eslint/no-require-imports -- Isolated PostgreSQL harness. */
const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

// Explicit opt-in keeps the frontend dependency tree unchanged. No URL accepted.
const read = name => fs.readFileSync(path.join(__dirname, '..', name), 'utf8')
const migration = read('supabase/migrations/20261214010000_transaction_import_foundation.sql')
const audit = read('scripts/db/transaction_integrity_preflight.sql')

test('transaction import foundation on disposable PostgreSQL', {
  skip: !process.env.TEST_PGLITE_DIR && 'Set TEST_PGLITE_DIR to the temporary install directory',
}, async t => {
  const { PGlite } = require(require.resolve('@electric-sql/pglite', { paths: [process.env.TEST_PGLITE_DIR] }))
  const db = new PGlite()
  t.after(() => db.close())
  const rows = async sql => (await db.query(sql)).rows
  const proof = async (sql = audit) => (await db.exec(sql)).map(r => r.rows).filter(r => r.length)
  const rejects = (sql, code) => assert.rejects(db.exec(sql), { code })
  await db.exec(`
    CREATE ROLE anon;
    CREATE ROLE authenticated;
    CREATE ROLE service_role BYPASSRLS;
    CREATE TABLE public.property_transactions_v2 (
      id bigint PRIMARY KEY, source text, address text, transaction_date date,
      transaction_price numeric, metadata jsonb, UNIQUE(address, transaction_date, transaction_price)
    );
    INSERT INTO public.property_transactions_v2 VALUES
      (1, 'realis', '1 TEST WAY #01-02', '2026-01-03', 20, '{"other":1}'),
      (2, 'data_gov_hdb', '2 TEST WAY', '2026-02-01', 30, NULL),
      (3, 'ura_private', NULL, '2026-02-01', 40, '{}');
  `)
  const before = await proof()
  assert.equal(before.length, 3)
  assert.equal(before[0].at(-1).rows, 3)
  assert.equal(before[1].length, 2)
  assert.equal(before[2][0].ids_sha256.length, 64)
  // Counterfactual SELECTs, with no edits to the fixture table. A different
  // non-key field must change content even with identical IDs and counts.
  const simulate = columns => proof(audit.replace('FROM public.property_transactions_v2 t',
    'FROM (SELECT ' + columns + ' FROM public.property_transactions_v2) t'))
  const altered = await simulate("id, source, address, transaction_date, transaction_price, '{}'::jsonb AS metadata")
  const rekeyed = await simulate('id + 1 AS id, source, address, transaction_date, transaction_price, metadata')
  assert.deepEqual(altered[0], before[0])
  assert.deepEqual(altered[2].map(r => r.ids_sha256), before[2].map(r => r.ids_sha256))
  assert.notDeepEqual(altered[2].map(r => r.content_sha256), before[2].map(r => r.content_sha256))
  assert.notDeepEqual(rekeyed[2].map(r => r.ids_sha256), before[2].map(r => r.ids_sha256))
  const original = await rows('SELECT * FROM public.property_transactions_v2 ORDER BY id')
  await db.exec('BEGIN;' + migration + 'ROLLBACK;')
  assert.deepEqual(await rows("SELECT to_regnamespace('transaction_import') AS n"), [{ n: null }])
  assert.deepEqual(await proof(), before)
  await db.exec('BEGIN;' + migration + 'COMMIT;')

  const batch = `INSERT INTO transaction_import.batches(source, source_reference, file_sha256, parser_version)
    VALUES ('data_gov_hdb', 'synthetic', repeat('a',64), '1')`
  const record = (line, occurrence) => `INSERT INTO transaction_import.records
    (batch_id,source,row_number,raw_fields,normalised,fingerprint,occurrence,result,conflict_codes)
    SELECT id,source,${line},'{"month":"2026-01"}','{"period":"2026-01","precision":"month"}',repeat('b',64),${occurrence},
           'ambiguous',ARRAY['live_key_collision'] FROM transaction_import.batches`
  await rejects('BEGIN;' + batch + ';' + record(1, 1) + ';' + record(2, 1), '23505')
  await db.exec('ROLLBACK')
  assert.deepEqual(await rows('SELECT * FROM transaction_import.batches'), [])
  await db.exec(batch)
  await rejects(batch, '23505')
  await db.exec(record(1, 1) + ';' + record(2, 2))
  await rejects(`UPDATE transaction_import.records
    SET normalised = normalised || '{"unit_identity":"1 TEST WAY #01-02"}'::jsonb`, '23514')
  await rejects("UPDATE transaction_import.records SET result = 'exact'", '23514')
  await db.exec(`INSERT INTO transaction_import.records
    (batch_id,source,row_number,raw_fields,result,validation_codes)
    SELECT id,source,3,'{"month":"bad"}','invalid',ARRAY['invalid_date'] FROM transaction_import.batches`)
  await rejects("UPDATE transaction_import.records SET review_status = 'not_required'", '23514')
  assert.deepEqual(await rows('SELECT total, ambiguous, invalid, pending_review FROM transaction_import.batch_counts'),
    [{ total: 3, ambiguous: 2, invalid: 1, pending_review: 3 }])
  for (const role of ['anon', 'authenticated', 'service_role']) {
    await db.exec('SET ROLE ' + role)
    for (const relation of ['records', 'batches', 'batch_counts']) {
      await rejects('SELECT * FROM transaction_import.' + relation, '42501')
    }
    await rejects(batch, '42501')
    await db.exec('RESET ROLE')
  }
  // Even with accidental ACL grants, RLS must hide data from an ordinary role.
  await db.exec(`BEGIN;
    GRANT USAGE ON SCHEMA transaction_import TO authenticated;
    GRANT SELECT ON ALL TABLES IN SCHEMA transaction_import TO authenticated;
    SET LOCAL ROLE authenticated;`)
  for (const relation of ['records', 'batches', 'batch_counts']) {
    assert.deepEqual(await rows('SELECT * FROM transaction_import.' + relation), [])
  }
  await db.exec('ROLLBACK')
  await db.exec(`INSERT INTO transaction_import.batches(source, source_reference, file_sha256, parser_version)
    VALUES ('ura_private','api',repeat('c',64),'3'),('realis','export',repeat('d',64),'3')`)
  const insert = (source, doc, flags = '{}') => `INSERT INTO transaction_import.records
    (batch_id,source,row_number,raw_fields,normalised,fingerprint,occurrence,result,conflict_codes)
    SELECT id,source,1,'{}','${JSON.stringify(doc)}',repeat('e',64),1,'new','${flags}'
    FROM transaction_import.batches WHERE source='${source}'`
  const api = { period: '2026-01', precision: 'month', unit_identity: null }
  const unit = { period: '2024-02-29', precision: 'day', unit_identity: '12 TEST RD #04-09',
    property_type: 'Apartment', number_of_units: 1 }
  await t.test('API precision and live claims follow the parent batch', async () => {
    await rejects(insert('ura_private', unit, '{live_key_unknown}'), '23514')
    await rejects(insert('ura_private', { ...api, unit_identity: unit.unit_identity }, '{live_key_unknown}'), '23514')
    await rejects(insert('ura_private', api), '23514')
    await db.exec(insert('ura_private', api, '{live_key_unknown}'))
    const update = changes => `UPDATE transaction_import.records SET ${changes} WHERE source='ura_private'`
    await rejects(update("result='exact',matched_live=true"), '23514')
    await rejects(update("source='data_gov_hdb'"), '23503')
    await db.exec(update("result='exact',matched_prior=true"))
  })
  await t.test('calendar dates, unit identity and review status are enforced', async () => {
    for (const bad of [{ period: '2026-02-29' }, { period: '2026-02-31' }, { period: '2026-13-01' },
      { unit_identity: null }, { unit_identity: '12 TEST RD #00-00' }, { number_of_units: 2 },
      { bulk: true }, { precision: 'month', period: '2026-01' }]) {
      await rejects(insert('realis', { ...unit, ...bad }), '23514')
    }
    await db.exec(insert('realis', unit))
    const update = changes => `UPDATE transaction_import.records SET ${changes} WHERE source='realis'`
    await rejects(update("validation_codes=ARRAY['invalid_price']"), '23514')
    await rejects(update("review_status='reviewed',reviewed_at=now(),reviewed_by=' '"), '23514')
    await rejects(update("result='exact',matched_live=true,conflict_codes=ARRAY['multiple_live_candidates']"), '23514')
    await db.exec(update("result='exact',matched_live=true,review_status='not_required'"))
  })
  assert.deepEqual(await rows('SELECT * FROM public.property_transactions_v2 ORDER BY id'), original)
  assert.deepEqual(await proof(), before)
})
