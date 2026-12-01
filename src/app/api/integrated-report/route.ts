import { createHash, timingSafeEqual } from 'node:crypto'
import { after } from 'next/server'
import { capture, deliverDue, parseCapture } from '@/lib/homevalueOutbox'
import { outboxRPC } from '@/lib/homevalueOutboxServer'

export const maxDuration = 60
const reply = (status: number, captured = false) => Response.json({ captured }, { status, headers: { 'Cache-Control': 'no-store' } })
const digest = (s: string) => createHash('sha256').update(s).digest()

export async function POST(req: Request) {
  const token = process.env.HOMEVALUE_INTEGRATED_INTAKE_TOKEN
  const origin = process.env.HOMEVALUE_INTEGRATED_REPORT_ORIGIN
  if (process.env.HOMEVALUE_INTEGRATED_CAPTURE_ENABLED !== 'true' || !token || !origin) return reply(503)
  if (!timingSafeEqual(digest(req.headers.get('authorization') || ''), digest('Bearer ' + token))) return reply(401)

  let input
  try {
    const text = await req.text()
    if (Buffer.byteLength(text) > 32000) return reply(413)
    const { envelope, reportUrl, floorLevel, builtAreaSqm, category } = JSON.parse(text)
    input = parseCapture(envelope)
    if (process.env.VERCEL_ENV !== 'production' && (!process.env.HOMEVALUE_TEST_RECIPIENT || input.payload.phone !== process.env.HOMEVALUE_TEST_RECIPIENT)) return reply(422)
    const url = new URL(reportUrl)
    if (input.kind !== 'lead' || !['hdb','condo','ec','landed'].includes(category)
      || url.origin !== origin || url.protocol !== 'https:' || url.username || url.password
      || url.pathname !== '/homevalue/report' || url.search || !/^#[-_A-Za-z0-9]{20,20000}$/.test(url.hash)
      || (floorLevel !== null && (!Number.isInteger(floorLevel) || floorLevel < 1 || floorLevel > 100))
      || (builtAreaSqm !== null && (typeof builtAreaSqm !== 'number' || !Number.isFinite(builtAreaSqm) || builtAreaSqm <= 0 || builtAreaSqm > 20000))) return reply(400)
    input.payload = { ...input.payload, pageSource:'NexDoor website HomeValue', reportUrl:url.href, floorLevel, builtAreaSqm, propertyCategory:category }
  } catch { return reply(400) }

  try {
    const rpc = outboxRPC()
    const result = await capture(rpc, input)
    if (!result.ok || result.review) return reply(result.review ? 409 : 503)
    const id = input.id
    if (result.state === 'pending') after(async () => {
      const officeUrl = process.env.HOMEVALUE_INTEGRATED_OFFICE_URL || process.env.NEXDOOR_OFFICE_URL
      const access = process.env.VERCEL_ENV === 'preview' && officeUrl && new URL(officeUrl).hostname.endsWith('.vercel.app') && process.env.HOMEVALUE_INTEGRATED_OFFICE_URL
        ? process.env.HOMEVALUE_OFFICE_PREVIEW_ACCESS : undefined
      await deliverDue(rpc, { officeUrl, token:process.env.HOMEVALUE_OFFICE_SYNC_TOKEN }, id, (url, options) => {
        const headers = new Headers(options?.headers)
        if (access) headers.set('x-vercel-protection-bypass', access)
        return fetch(url, { ...options, headers })
      })
    })
    return reply(200, true)
  } catch { return reply(503) }
}
