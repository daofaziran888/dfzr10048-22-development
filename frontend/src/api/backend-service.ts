import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// ---------------------------------------------------------------------------
// 实际片段 / 落盘回执 / 领取对账 / 可验证进度
// ---------------------------------------------------------------------------

export type FragmentStatus = {
  key?: string
  batch?: string
  seq?: number | string
  shard_id?: number | null
  shard_code?: string
  retrievable: boolean
  size: number
  empty_receipt?: boolean
  checksum_expected?: string
  checksum_actual?: string
  checksum?: string
  checksum_match: boolean
  has_receipt: boolean
  receipt?: Record<string, unknown> | null
  registered: boolean
  recovered?: boolean
  orphan?: boolean
  verifiable: boolean
  counted_bytes?: number
  missing_bases?: string[]
  resend_count?: number
  message?: string
  ok?: boolean
  duplicate?: boolean
  [field: string]: unknown
}

export type BatchProgress = {
  batch: string
  total_count: number
  verifiable_count: number
  verified_bytes: number
  frontier_seq: number | null
  next_blocking_seq: number | null
  blockers: { seq: number | string; reasons: string[] }[]
  items: FragmentStatus[]
}

function withQuery(path: string, query: Record<string, string | number | undefined | null>): string {
  const params = new URLSearchParams()
  Object.entries(query).forEach(([key, value]) => {
    if (value !== undefined && value !== null && String(value) !== '') {
      params.set(key, String(value))
    }
  })
  const qs = params.toString()
  return qs ? `${path}?${qs}` : path
}

export async function listFragments(batch = ''): Promise<FragmentStatus[]> {
  const response = await request(withQuery('/api/media_shard/fragments', { batch }))
  if (!response.ok) throw new Error('实际片段列表读取失败')
  const payload = await response.json()
  return (payload.items ?? []) as FragmentStatus[]
}

export async function submitFragment(values: {
  batch: string
  seq: string | number
  checksum?: string
  content?: string
  content_base64?: string
  empty?: boolean
  shard_id?: number | null
  shard_code?: string
}): Promise<FragmentStatus> {
  const response = await request('/api/media_shard/fragments', {
    method: 'POST',
    body: JSON.stringify(values),
  })
  return (await response.json()) as FragmentStatus
}

export async function fetchReceipt(query: {
  batch?: string
  seq?: string | number
  shard_id?: number | null
  shard_code?: string
}): Promise<FragmentStatus> {
  const response = await request(withQuery('/api/media_shard/fragments/receipt', query))
  if (!response.ok) throw new Error('落盘回执读取失败')
  return (await response.json()) as FragmentStatus
}

export function fragmentDownloadUrl(query: {
  batch?: string
  seq?: string | number
  shard_id?: number | null
}): string {
  return withQuery('/api/media_shard/fragments/download', query)
}

export async function claimShard(values: {
  batch: string
  seq: string | number
  checksum: string
}): Promise<FragmentStatus> {
  const response = await request('/api/shard_watermark/claim', {
    method: 'POST',
    body: JSON.stringify(values),
  })
  return (await response.json()) as FragmentStatus
}

export async function fetchProgress(batch = ''): Promise<{ batches: BatchProgress[] }> {
  const response = await request(withQuery('/api/shard_watermark/progress', { batch }))
  if (!response.ok) throw new Error('可验证进度读取失败')
  return await response.json()
}
