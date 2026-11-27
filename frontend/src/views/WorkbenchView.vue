<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button
          v-if="meta.key === 'media_shard'"
          class="btn primary"
          data-testid="open-submit-fragment"
          type="button"
          @click="openFragmentModal()"
        >
          <span data-testid="submit-fragment-open">提交实际片段</span>
        </button>
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
      <article v-if="meta.key === 'media_shard'" class="stat-card" data-testid="fragment-stat-card">
        <span class="stat-label">实物片段 / 可验证</span>
        <strong class="stat-value" data-testid="fragment-stat-value">
          {{ fragments.length }} / {{ fragments.filter((x) => x.verifiable).length }}
        </strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <!-- 分片水位（进度页）：持批次 / 片号 / 校验值领取并核对恢复状态 -->
    <section
      v-if="meta.key === 'shard_watermark'"
      class="claim-panel"
      data-testid="claim-panel"
    >
      <div data-testid="shard-claim-panel">
        <h3>分片领取与恢复对账</h3>
        <p class="panel-tip">
          值班员凭「批次（轮次）+ 片号 + 校验值」抢先领取：系统只认磁盘可取回且重算校验匹配的字节，
          并逐项列出尚缺依据；空回执不得跳过。
        </p>
        <form class="claim-form" data-testid="claim-form" @submit.prevent="submitClaim">
          <label class="claim-field">
            <span>批次</span>
            <input
              v-model="claimForm.batch"
              data-testid="claim-batch"
              name="batch"
              placeholder="如 A（轮次 A）"
              autocomplete="off"
            />
          </label>
          <label class="claim-field">
            <span>片号</span>
            <input
              v-model="claimForm.seq"
              data-testid="claim-seq"
              name="seq"
              placeholder="如 2"
              autocomplete="off"
            />
          </label>
          <label class="claim-field grow">
            <span>校验值</span>
            <input
              v-model="claimForm.checksum"
              data-testid="claim-checksum"
              name="checksum"
              placeholder="8 位 md5 前缀或完整 md5 / sha256"
              autocomplete="off"
            />
          </label>
          <button class="btn primary" data-testid="claim-submit" type="submit" :disabled="claiming">
            <span data-testid="claim-button">{{ claiming ? '核对中…' : '领取' }}</span>
          </button>
          <button class="btn" data-testid="progress-query" type="button" @click="queryProgress">
            查询进度
          </button>
        </form>

        <div
          v-if="claimError"
          class="inline-error"
          data-testid="claim-error"
          role="alert"
        >{{ claimError }}</div>

        <div
          v-if="claimResult"
          class="claim-result"
          data-testid="claim-result"
          :data-restored="String(!!claimResult.recovered)"
          :data-verifiable="String(!!claimResult.verifiable)"
          :data-match="String(!!claimResult.checksum_match)"
        >
          <div class="badge-row">
            <span class="badge" :class="claimResult.recovered || claimResult.retrievable ? 'ok' : 'bad'" data-testid="claim-restored">
              {{ claimResult.recovered || claimResult.retrievable ? '已恢复：磁盘实物可取回' : '未恢复：缺少可取回实物' }}
            </span>
            <span class="badge" :class="claimResult.checksum_match ? 'ok' : 'bad'" data-testid="claim-match">
              {{ claimResult.checksum_match ? '校验匹配' : '校验不匹配 / 缺校验依据' }}
            </span>
            <span class="badge" :class="claimResult.has_receipt ? 'ok' : 'warn'" data-testid="claim-receipt">
              {{ claimResult.has_receipt ? '落盘回执齐全' : '缺少落盘回执' }}
            </span>
            <span class="badge" :class="claimResult.registered ? 'ok' : 'warn'" data-testid="claim-registered">
              {{ claimResult.registered ? '元信息已登记' : '元信息未登记（来源补报在途）' }}
            </span>
            <span v-if="claimResult.empty_receipt" class="badge bad" data-testid="claim-empty-receipt">
              空回执：无实际字节，不得跳过
            </span>
          </div>
          <p class="claim-message" data-testid="claim-message">{{ claimResult.message }}</p>
          <ul v-if="(claimResult.missing_bases || []).length" class="missing-list" data-testid="claim-missing-list">
            <li
              v-for="(item, idx) in claimResult.missing_bases"
              :key="idx"
              class="missing-item"
              data-testid="claim-missing"
            >还缺依据：{{ item }}</li>
          </ul>
          <div class="claim-actions">
            <a
              v-if="claimResult.retrievable && claimResult.checksum_match"
              class="btn primary"
              data-testid="claim-download"
              :href="fragmentDownloadUrl({ batch: claimForm.batch, seq: claimForm.seq })"
              :download="`${claimForm.batch}-${claimForm.seq}.bin`"
            >下载 {{ claimForm.batch }}/{{ claimForm.seq }} 片段</a>
            <button class="btn ghost" data-testid="claim-refresh" type="button" @click="refreshProgress()">
              刷新各批次可验证进度
            </button>
          </div>
        </div>
      </div>

      <!-- 各批次可验证进度总览：刷新 / 重进页面后直接从磁盘对账结果渲染 -->
      <div class="batch-progress" data-testid="batch-progress">
        <h3>各轮（批次）可验证进度</h3>
        <p v-if="!progressBatches.length" class="panel-tip" data-testid="progress-empty">
          磁盘仓库中还没有实际片段或回执。
        </p>
        <article
          v-for="batch in progressBatches"
          :key="batch.batch"
          class="progress-card"
          :data-testid="`progress-batch-${batch.batch}`"
          :data-batch="batch.batch"
          :data-frontier="String(batch.frontier_seq ?? '')"
        >
          <header class="progress-head">
            <strong>{{ batch.batch }} 轮（批次 {{ batch.batch }}）</strong>
            <span :data-testid="`progress-count-${batch.batch}`">
              可验证 {{ batch.verifiable_count }}/{{ batch.total_count }} 片
            </span>
            <span :data-testid="`progress-frontier-${batch.batch}`">
              可验证位置：{{ batch.frontier_seq == null ? '无连续片' : batch.frontier_seq }}
            </span>
            <span :data-testid="`progress-bytes-${batch.batch}`">
              计入字节：{{ batch.verified_bytes }}
            </span>
            <span
              v-if="batch.next_blocking_seq != null"
              class="badge bad"
              :data-testid="`progress-blocker-${batch.batch}`"
            >
              阻断于 {{ batch.batch }}/{{ batch.next_blocking_seq }}（不得跳过）
            </span>
          </header>
          <ul class="progress-items">
            <li
              v-for="item in batch.items"
              :key="String(item.key)"
              class="progress-item"
              :data-testid="`progress-item-${item.batch}-${item.seq}`"
              :data-verifiable="String(!!item.verifiable)"
            >
              <span class="pi-id">{{ item.batch }}/{{ item.seq }}</span>
              <span class="badge" :class="item.retrievable ? 'ok' : 'bad'">
                {{ item.retrievable ? `可取回 ${item.size}B` : '不可取回' }}
              </span>
              <span class="badge" :class="item.checksum_match ? 'ok' : 'bad'">
                {{ item.checksum_match ? '校验匹配' : '校验不符/缺依据' }}
              </span>
              <span class="badge" :class="item.has_receipt ? 'ok' : 'warn'">
                {{ item.has_receipt ? '有回执' : '缺回执' }}
              </span>
              <span v-if="item.empty_receipt" class="badge bad">空回执·不得跳过</span>
              <a
                v-if="item.retrievable && item.checksum_match"
                class="link"
                :data-testid="`progress-download-${item.batch}-${item.seq}`"
                :href="fragmentDownloadUrl({ batch: item.batch, seq: item.seq })"
                :download="`${item.batch}-${item.seq}.bin`"
              >下载正确的片</a>
            </li>
          </ul>
        </article>
      </div>
    </section>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column">{{ row[column] ?? '—' }}</td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="onRowAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table>

    <!-- 媒体分片：实际片段实物 / 回执 / 下载 对账表（独立样式类，不干扰通用数据表） -->
    <section v-if="meta.key === 'media_shard'" class="fragment-panel" data-testid="fragment-panel">
      <div class="fragment-head">
        <h3>实际片段落盘与对账</h3>
        <div class="page-actions">
          <button class="btn" data-testid="fragment-refresh" type="button" @click="loadFragments">刷新实物/回执</button>
          <button class="btn primary" data-testid="fragment-open" type="button" @click="openFragmentModal()">
            提交实际片段
          </button>
        </div>
      </div>
      <p v-if="fragmentMessage" class="inline-ok" data-testid="fragment-feedback">{{ fragmentMessage }}</p>
      <p v-if="fragmentError" class="inline-error" data-testid="fragment-error">{{ fragmentError }}</p>
      <table class="fragment-table">
        <thead>
          <tr>
            <th>批次/片号</th>
            <th>字节</th>
            <th>可取回</th>
            <th>校验匹配</th>
            <th>落盘回执</th>
            <th>登记</th>
            <th>计入进度</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="item in fragments"
            :key="String(item.key)"
            :data-testid="`fragment-row-${item.batch}-${item.seq}`"
            :data-verifiable="String(!!item.verifiable)"
          >
            <td>
              <span data-testid="fragment-id">{{ item.batch }}/{{ item.seq }}</span>
              <span v-if="item.resend_count" class="resend-tag" :data-testid="`fragment-resend-${item.batch}-${item.seq}`">
                重送×{{ item.resend_count }}（只计一次）
              </span>
            </td>
            <td :data-testid="`fragment-size-${item.batch}-${item.seq}`">{{ item.size }}</td>
            <td>{{ item.retrievable ? '是' : '否' }}</td>
            <td :class="item.checksum_match ? 'ok-text' : 'error-text'">
              {{ item.checksum_match ? `匹配 ${item.checksum_actual || ''}` : '不匹配/缺依据' }}
            </td>
            <td>
              <span v-if="item.empty_receipt" class="badge bad" :data-testid="`fragment-empty-${item.batch}-${item.seq}`">空回执</span>
              <span v-else :class="item.has_receipt ? 'ok-text' : 'warn-text'">{{ item.has_receipt ? '已出回执' : '缺回执（孤儿实物）' }}</span>
            </td>
            <td>{{ item.registered ? '已登记' : '补报在途' }}</td>
            <td>
              <strong :class="item.verifiable ? 'ok-text' : 'warn-text'">
                {{ item.verifiable ? '是' : '否' }}
              </strong>
            </td>
            <td class="row-actions">
              <button
                class="link"
                type="button"
                :data-testid="`fragment-receipt-${item.batch}-${item.seq}`"
                @click="openReceiptModal({ batch: String(item.batch ?? ''), seq: item.seq })"
              >查看落盘回执</button>
              <a
                v-if="item.retrievable && item.checksum_match"
                class="link"
                :data-testid="`fragment-download-${item.batch}-${item.seq}`"
                :href="fragmentDownloadUrl({ batch: item.batch, seq: item.seq })"
                :download="`${item.batch}-${item.seq}.bin`"
              >下载片段</a>
            </td>
          </tr>
          <tr v-if="!fragments.length">
            <td colspan="8" class="empty-state" data-testid="fragment-empty">
              尚无实际片段：点击「提交实际片段」保存字节并取得落盘回执
            </td>
          </tr>
        </tbody>
      </table>
    </section>

    <!-- 通用登记弹窗 -->
    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <input v-model="createValues[field]" :data-testid="`create-${field}`" required />
        </label>
        <!-- 媒体分片可选的批次/片号身份，用于把元信息行与实物、回执对账（不设必填，兼容原登记） -->
        <template v-if="meta.key === 'media_shard'">
          <label class="create-field">
            <span>批次/轮次（可选，如 A）</span>
            <input v-model="createValues['批次']" data-testid="create-批次" name="批次" />
          </label>
          <label class="create-field">
            <span>片号（可选，如 2）</span>
            <input v-model="createValues['片号']" data-testid="create-片号" name="片号" />
          </label>
        </template>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <!-- 提交实际片段弹窗 -->
    <div v-if="showFragmentModal" class="modal-backdrop" data-testid="fragment-modal" @click.self="closeFragmentModal">
      <form class="modal" data-testid="submit-fragment-modal" @submit.prevent="submitFragmentForm">
        <h3>提交实际片段</h3>
        <p class="panel-tip">
          字节会原子写入磁盘仓库并出具落盘回执；同一「批次 + 片号」重送自动去重，只计一次，
          不同批次（轮次）的同片号分别保留实物。
        </p>
        <div class="form-grid">
          <label class="create-field">
            <span>批次（轮次）</span>
            <input v-model="fragmentForm.batch" data-testid="fragment-batch" name="batch" placeholder="如 A" autocomplete="off" />
          </label>
          <label class="create-field">
            <span>片号</span>
            <input v-model="fragmentForm.seq" data-testid="fragment-seq" name="seq" placeholder="如 2" autocomplete="off" />
          </label>
        </div>
        <label class="create-field">
          <span>校验值（留空则按内容实时计算；可填 8 位 md5 前缀或完整值）</span>
          <input v-model="fragmentForm.checksum" data-testid="fragment-checksum" name="checksum" autocomplete="off" />
        </label>
        <label class="create-field">
          <span>关联分片编号（可选）</span>
          <input v-model="fragmentForm.shard_code" data-testid="fragment-code" name="shard_code" placeholder="如 SHRD-0002" autocomplete="off" />
        </label>
        <label class="create-field">
          <span>片段内容（文本字节；与文件二选一，文件优先）</span>
          <textarea
            v-model="fragmentForm.content"
            class="fragment-textarea"
            data-testid="fragment-content"
            name="content"
            rows="4"
            placeholder="粘贴实际片段内容…"
          ></textarea>
        </label>
        <label class="create-field">
          <span>或选择实际片段文件（按原始字节 Base64 上传）</span>
          <input type="file" data-testid="fragment-file" name="file" @change="onFragmentFile" />
          <span v-if="fragmentForm.fileName" class="panel-tip" data-testid="fragment-file-name">
            已选择文件：{{ fragmentForm.fileName }}
          </span>
        </label>
        <label class="create-field inline-check">
          <input v-model="fragmentForm.empty" type="checkbox" data-testid="fragment-empty" />
          <span>只登记空回执（无实际字节；空回执片段进度不得跳过）</span>
        </label>
        <p v-if="fragmentFormError" class="inline-error" data-testid="fragment-form-error">{{ fragmentFormError }}</p>
        <div class="page-actions">
          <button class="btn" type="button" data-testid="cancel-fragment" @click="closeFragmentModal">取消</button>
          <button class="btn primary" data-testid="submit-fragment" type="submit" :disabled="submittingFragment">
            <span data-testid="confirm-submit-fragment">{{ submittingFragment ? '提交中…' : '确认提交' }}</span>
          </button>
        </div>
      </form>
    </div>

    <!-- 落盘回执弹窗 -->
    <div v-if="showReceiptModal" class="modal-backdrop" data-testid="receipt-modal" @click.self="closeReceiptModal">
      <div class="modal" data-testid="shard-receipt-modal">
        <h3>查看落盘回执</h3>
        <div v-if="receiptLoading" data-testid="receipt-loading">回执读取中…</div>
        <template v-else-if="receipt">
          <div v-if="!receipt.has_receipt && !receipt.empty_receipt" class="receipt-missing" data-testid="receipt-not-found">
            <p><strong>未查询到正式落盘回执（登记可能中断）。</strong></p>
            <p v-if="receipt.retrievable">
              但磁盘实物已恢复：{{ receipt.size }} 字节，实时校验
              <span :class="receipt.checksum_match ? 'ok-text' : 'error-text'">
                {{ receipt.checksum_match ? '匹配' : '不匹配' }}
              </span>。
            </p>
            <p v-else>磁盘上也没有可取回的非空实物。</p>
          </div>
          <div v-else-if="receipt.empty_receipt" class="receipt-empty" data-testid="empty-receipt">
            <strong>空回执：</strong>该批次/片号只有空回执，没有可取回的实际字节与校验依据，进度不得跳过。
          </div>
          <dl class="receipt-grid">
            <dt>回执编号</dt><dd data-testid="receipt-id">{{ receipt.receipt?.receipt_id || receipt.receipt_id || '—' }}</dd>
            <dt>批次/片号</dt><dd data-testid="receipt-batch">{{ receipt.batch }}/{{ receipt.seq }}</dd>
            <dt>落盘字节</dt><dd data-testid="receipt-size">{{ receipt.size }}（空回执：{{ receipt.empty_receipt ? '是' : '否' }}）</dd>
            <dt>校验值</dt><dd data-testid="receipt-checksum">{{ receipt.checksum_actual || receipt.checksum_expected || '—' }}</dd>
            <dt>落盘时间</dt><dd data-testid="receipt-time">{{ receipt.receipt?.落盘时间 || receipt.updated_at || '—' }}</dd>
            <dt>存储路径</dt><dd class="mono" data-testid="receipt-path">{{ receipt.receipt?.stored_path || '—' }}</dd>
            <dt>对账结论</dt>
            <dd data-testid="receipt-status">
              可取回={{ receipt.retrievable ? '是' : '否' }}；
              校验匹配={{ receipt.checksum_match ? '是' : '否' }}；
              可计入进度={{ receipt.verifiable ? '是' : '否' }}
            </dd>
          </dl>
          <ul v-if="(receipt.missing_bases || []).length" class="missing-list">
            <li v-for="(item, idx) in receipt.missing_bases" :key="idx" class="missing-item">还缺依据：{{ item }}</li>
          </ul>
          <pre class="receipt-detail" data-testid="receipt-detail">{{ JSON.stringify(receipt.receipt || receipt, null, 2) }}</pre>
          <div class="page-actions">
            <a
              v-if="receipt.retrievable && receipt.checksum_match"
              class="btn primary"
              data-testid="receipt-download"
              :href="fragmentDownloadUrl({ batch: receipt.batch, seq: receipt.seq })"
              :download="`${receipt.batch}-${receipt.seq}.bin`"
            >下载片段</a>
            <button class="btn" type="button" data-testid="close-receipt" @click="closeReceiptModal">关闭</button>
          </div>
        </template>
        <div v-else class="receipt-missing" data-testid="receipt-error">{{ receiptError || '回执读取失败' }}</div>
      </div>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="noticeMessage" class="ok-text" data-testid="notice-message">{{ noticeMessage }}</span>
      <span v-if="errorMessage" class="error-text" data-testid="error-message">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  claimShard,
  createEntry,
  downloadEntries,
  fetchProgress,
  fetchReceipt,
  fragmentDownloadUrl,
  listEntries,
  listFragments,
  moduleMeta,
  runAction as applyAction,
  submitFragment,
  type BatchProgress,
  type FragmentStatus,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const noticeMessage = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: rows.value.filter((row) => row.status === meta.statuses[1]).length },
  {
    label: meta.metrics[2],
    value: rows.value.filter((row) => row.status === meta.statuses[meta.statuses.length - 1]).length,
  },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

// ----- 实际片段 / 回执 -----
const fragments = ref<FragmentStatus[]>([])
const fragmentMessage = ref('')
const fragmentError = ref('')
const showFragmentModal = ref(false)
const submittingFragment = ref(false)
const fragmentFormError = ref('')
const fragmentForm = ref({
  batch: '',
  seq: '',
  checksum: '',
  shard_code: '',
  content: '',
  content_base64: '',
  fileName: '',
  empty: false,
  shard_id: null as number | null,
})

async function loadFragments() {
  try {
    fragments.value = await listFragments()
  } catch (error) {
    fragmentError.value = error instanceof Error ? error.message : '实际片段读取失败'
  }
}

function resetFragmentForm() {
  fragmentForm.value = {
    batch: '', seq: '', checksum: '', shard_code: '', content: '',
    content_base64: '', fileName: '', empty: false, shard_id: null,
  }
  fragmentFormError.value = ''
}

function openFragmentModal(row?: EntryRow) {
  resetFragmentForm()
  if (row) {
    fragmentForm.value.shard_id = Number(row.id)
    fragmentForm.value.shard_code = String(row['分片编号'] ?? '')
    fragmentForm.value.batch = String(row['批次'] ?? row['轮次'] ?? '')
    const seq = row['片号'] ?? row['分片序号'] ?? ''
    fragmentForm.value.seq = String(seq)
    fragmentForm.value.checksum = String(row['校验和'] ?? '')
  }
  fragmentMessage.value = ''
  fragmentError.value = ''
  showFragmentModal.value = true
}

function closeFragmentModal() {
  showFragmentModal.value = false
}

function onFragmentFile(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file) return
  const reader = new FileReader()
  reader.onload = () => {
    const dataUrl = String(reader.result || '')
    fragmentForm.value.content_base64 = dataUrl.includes(',') ? dataUrl.split(',').pop() || '' : dataUrl
    fragmentForm.value.fileName = file.name
    fragmentForm.value.empty = false
  }
  reader.onerror = () => {
    fragmentFormError.value = '文件读取失败，请重试'
  }
  reader.readAsDataURL(file)
}

async function submitFragmentForm() {
  fragmentFormError.value = ''
  if (!fragmentForm.value.batch.trim() || String(fragmentForm.value.seq).trim() === '') {
    fragmentFormError.value = '必须填写批次（轮次）与片号'
    return
  }
  submittingFragment.value = true
  try {
    const useFile = !!fragmentForm.value.content_base64
    const result = await submitFragment({
      batch: fragmentForm.value.batch.trim(),
      seq: fragmentForm.value.seq,
      checksum: fragmentForm.value.checksum.trim(),
      shard_code: fragmentForm.value.shard_code.trim(),
      shard_id: fragmentForm.value.shard_id,
      ...(fragmentForm.value.empty
        ? { empty: true, content: '' }
        : useFile
          ? { content_base64: fragmentForm.value.content_base64 }
          : { content: fragmentForm.value.content }),
    })
    if (result.ok === false) {
      fragmentFormError.value = String(result.message || '片段提交被拒（可能同轮同号内容冲突）')
      return
    }
    fragmentMessage.value = String(result.message || '实际片段已提交并出具落盘回执')
    showFragmentModal.value = false
    resetFragmentForm()
    await Promise.all([loadFragments(), reload()])
  } catch (error) {
    fragmentFormError.value = error instanceof Error ? error.message : '片段提交失败'
  } finally {
    submittingFragment.value = false
  }
}

const showReceiptModal = ref(false)
const receiptLoading = ref(false)
const receipt = ref<FragmentStatus | null>(null)
const receiptError = ref('')

async function openReceiptModal(target: { batch?: string; seq?: string | number; shardId?: number; shardCode?: string }) {
  showReceiptModal.value = true
  receiptLoading.value = true
  receipt.value = null
  receiptError.value = ''
  try {
    receipt.value = await fetchReceipt({
      batch: target.batch,
      seq: target.seq,
      shard_id: target.shardId ?? null,
      shard_code: target.shardCode,
    })
  } catch (error) {
    receiptError.value = error instanceof Error ? error.message : '回执读取失败'
  } finally {
    receiptLoading.value = false
  }
}

function closeReceiptModal() {
  showReceiptModal.value = false
  receipt.value = null
}

// ----- 进度页：领取 + 各批次进度 -----
const claimForm = ref({ batch: '', seq: '', checksum: '' })
const claimResult = ref<FragmentStatus | null>(null)
const claimError = ref('')
const claiming = ref(false)
const progressBatches = ref<BatchProgress[]>([])

async function submitClaim() {
  claimError.value = ''
  claimResult.value = null
  if (!claimForm.value.batch.trim() || String(claimForm.value.seq).trim() === '') {
    claimError.value = '请填写批次与片号（校验值用于恢复对账）'
    return
  }
  claiming.value = true
  try {
    claimResult.value = await claimShard({
      batch: claimForm.value.batch.trim(),
      seq: claimForm.value.seq,
      checksum: claimForm.value.checksum.trim(),
    })
    // 先让后端把可验证位置回写水位表，再刷新通用表格，避免竞态。
    await refreshProgress()
    await reload()
  } catch (error) {
    claimError.value = error instanceof Error ? error.message : '领取核对失败'
  } finally {
    claiming.value = false
  }
}

async function queryProgress() {
  claimError.value = ''
  await refreshProgress(claimForm.value.batch.trim())
  await reload()
}

async function refreshProgress(batch = '') {
  try {
    const payload = await fetchProgress(batch)
    progressBatches.value = payload.batches || []
  } catch (error) {
    claimError.value = error instanceof Error ? error.message : '进度读取失败'
  }
}

// ----- 通用表格逻辑（保持原有 testid 与请求契约） -----
function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  createValues.value['批次'] = ''
  createValues.value['片号'] = ''
  errorMessage.value = ''
  showCreate.value = true
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  try {
    const result = await createEntry(meta.key, createValues.value)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    noticeMessage.value = result.message || '登记成功'
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '登记失败'
  } finally {
    creating.value = false
  }
}

async function onRowAction(action: string, row: EntryRow) {
  if (action === '提交实际片段') {
    openFragmentModal(row)
    return
  }
  if (action === '查看落盘回执') {
    await openReceiptModal({
      shardId: Number(row.id),
      shardCode: String(row['分片编号'] ?? ''),
      batch: String(row['批次'] ?? row['轮次'] ?? ''),
      seq: String(row['片号'] ?? row['分片序号'] ?? ''),
    })
    return
  }
  if (action === '下载片段') {
    // 优先按行 id 下载，后端会解析该行关联的实物。
    window.open(fragmentDownloadUrl({ shard_id: Number(row.id) }), '_blank')
    return
  }
  await runGenericAction(action, row)
}

async function runGenericAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    noticeMessage.value = result.message
    await Promise.all([reload(), meta.key === 'media_shard' ? loadFragments() : Promise.resolve()])
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

async function reload() {
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(async () => {
  if (meta.key === 'shard_watermark') {
    // 先对账并回写水位行，再拉通用表，保证进度位置与表格一致。
    await refreshProgress()
  }
  await reload()
  if (meta.key === 'media_shard') {
    await loadFragments()
  }
})
</script>
