import { FastifyRequest, FastifyReply } from 'fastify';
import { randomUUID } from 'crypto';
import fs from 'fs/promises';
import path from 'path';
import { prisma } from '../../lib/prisma';
import { redis } from '../../lib/redis';
import { logger } from '../../lib/logger';
import { searchProducts as tsSearchProducts } from '../../lib/typesense';

// ── Vendor bill scan: background job queue ─────────────────────
// POST stores the image, creates a job in Redis (TTL 1h) and returns
// { jobId } at once. One worker runs one scan at a time so scans never
// compete for the CPU. There is no automatic retry anywhere: a failed
// job stays failed until the user retries it.

const JOB_TTL_SEC     = 3600;
const QUEUE_KEY       = 'billscan:queue';
const LOCK_KEY        = 'billscan:worker:lock';
const LOCK_TTL_SEC    = 120;
const SCAN_TIMEOUT_MS = parseInt(process.env.BILLSCAN_TIMEOUT_MS ?? '900000', 10);

const jobKey    = (id: string) => `billscan:job:${id}`;
const cancelKey = (id: string) => `billscan:cancel:${id}`;
const activeKey = (storeId: string, userId: string) => `billscan:active:${storeId}:${userId}`;
const userKey   = (storeId: string, userId: string) => `billscan:user:${storeId}:${userId}`;

type JobStatus = 'queued' | 'running' | 'done' | 'failed';

interface ScanJob {
  jobId:       string;
  storeId:     string;
  userId:      string;
  status:      JobStatus;
  createdAt:   number;
  startedAt?:  number;
  finishedAt?: number;
  mode?:       string;
  imagePath:   string;
  mimeType:    string;
  result?:     Record<string, unknown>;
  error?:      { code: string; message: string };
}

function uploadDir(): string {
  return path.resolve(process.env.UPLOAD_DIR ?? path.join(process.cwd(), 'uploads'));
}
const scanDir = () => path.join(uploadDir(), 'bill-scans');

// ── Redis job store ────────────────────────────────────────────

async function loadJob(jobId: string): Promise<ScanJob | null> {
  const raw = await redis.get(jobKey(jobId));
  return raw ? (JSON.parse(raw) as ScanJob) : null;
}

async function saveJob(job: ScanJob, isNew = false): Promise<void> {
  let ttl = JOB_TTL_SEC;
  if (!isNew) {
    const left = await redis.ttl(jobKey(job.jobId));
    if (left > 0) ttl = left;
  }
  await redis.set(jobKey(job.jobId), JSON.stringify(job), 'EX', ttl);
}

async function releaseActive(job: ScanJob): Promise<void> {
  const key = activeKey(job.storeId, job.userId);
  if ((await redis.get(key)) === job.jobId) await redis.del(key);
}

/** Creates a job unless this user+store already has one queued/running. */
async function createJob(
  storeId: string, userId: string, image: Buffer | string, mimeType: string,
): Promise<{ jobId: string; existing: boolean }> {
  const aKey   = activeKey(storeId, userId);
  const active = await redis.get(aKey);
  if (active) {
    const j = await loadJob(active);
    if (j && (j.status === 'queued' || j.status === 'running')) {
      return { jobId: active, existing: true };
    }
    await redis.del(aKey); // stale pointer
  }

  const jobId = randomUUID();
  const won = await redis.set(aKey, jobId, 'EX', JOB_TTL_SEC, 'NX');
  if (!won) {
    const other = await redis.get(aKey);
    if (other) return { jobId: other, existing: true };
  }

  try {
    let imagePath: string;
    if (typeof image === 'string') {
      imagePath = image; // retry: reuse the stored image
    } else {
      const ext = mimeType.includes('png') ? 'png' : 'jpg';
      await fs.mkdir(scanDir(), { recursive: true });
      imagePath = path.join(scanDir(), `${jobId}.${ext}`);
      await fs.writeFile(imagePath, image);
    }
    const job: ScanJob = {
      jobId, storeId, userId, status: 'queued', createdAt: Date.now(),
      imagePath, mimeType,
    };
    await saveJob(job, true);
    await redis.rpush(QUEUE_KEY, jobId);
    await redis.lpush(userKey(storeId, userId), jobId);
    await redis.ltrim(userKey(storeId, userId), 0, 19);
    await redis.expire(userKey(storeId, userId), JOB_TTL_SEC);
  } catch (err) {
    await redis.del(aKey);
    throw err;
  }
  return { jobId, existing: false };
}

// ── Job view returned to the app ───────────────────────────────

async function viewOf(job: ScanJob, withResult: boolean) {
  let position = 0; // 0 = running/finished; 1 = next to run
  if (job.status === 'queued') {
    const queue = await redis.lrange(QUEUE_KEY, 0, -1);
    const idx = queue.indexOf(job.jobId);
    position = idx >= 0 ? idx + 1 : 1;
  }
  const end = job.finishedAt ?? Date.now();
  const result = job.result as Record<string, any> | undefined;
  return {
    jobId:          job.jobId,
    status:         job.status,
    position,
    elapsedSeconds: Math.max(0, Math.round((end - job.createdAt) / 1000)),
    createdAt:      new Date(job.createdAt).toISOString(),
    mode:           job.mode ?? null,
    vendorName:     result ? String(result['vendorName'] ?? '') : null,
    itemCount:      result ? ((result['items'] as unknown[]) ?? []).length : null,
    ...(withResult && job.status === 'done' ? { result: job.result } : {}),
    ...(job.status === 'failed' ? { error: job.error } : {}),
  };
}

/** A job marked running while no worker holds the lock was orphaned (server restart). */
async function reapIfOrphaned(job: ScanJob): Promise<ScanJob> {
  if (job.status === 'running' && !(await redis.exists(LOCK_KEY))) {
    job.status     = 'failed';
    job.finishedAt = Date.now();
    job.error      = { code: 'SCAN_INTERRUPTED', message: 'The server restarted while reading this bill. Please try again.' };
    await saveJob(job);
    await releaseActive(job);
  }
  return job;
}

// ── HTTP handlers ──────────────────────────────────────────────

// POST /:storeId/purchases/scan-bill?mode=tesseract|qwen2.5-vl|qwen2.5-vl-3b
export async function scanVendorBill(
  request: FastifyRequest<{ Params: { storeId: string }; Querystring: { mode?: string } }>,
  reply:   FastifyReply,
) {
  const data = await (request as any).file();
  if (!data) {
    return reply.status(400).send({
      success: false,
      error: { code: 'VALIDATION_ERROR', message: 'Image file required', statusCode: 400 },
    });
  }
  const chunks: Buffer[] = [];
  for await (const chunk of data.file) chunks.push(chunk);
  const fileBuffer = Buffer.concat(chunks);

  if (data.file.truncated) {
    return reply.status(413).send({
      success: false,
      error: { code: 'FILE_TOO_LARGE', message: 'Image is larger than 5 MB', statusCode: 413 },
    });
  }
  if (fileBuffer.length === 0) {
    return reply.status(400).send({
      success: false,
      error: { code: 'VALIDATION_ERROR', message: 'Empty file received', statusCode: 400 },
    });
  }

  const { jobId, existing } = await createJob(
    request.storeId, request.authUser.userId, fileBuffer, data.mimetype ?? 'image/jpeg',
  );
  if (!existing && request.query.mode) {
    const job = await loadJob(jobId);
    if (job) { job.mode = request.query.mode; await saveJob(job); }
  }
  return reply.status(202).send({ success: true, data: { jobId, existing } });
}

// GET /:storeId/purchases/scan-bill/:jobId
export async function getBillScan(
  request: FastifyRequest<{ Params: { storeId: string; jobId: string } }>,
  reply:   FastifyReply,
) {
  let job = await loadJob(request.params.jobId);
  if (!job || job.storeId !== request.storeId || job.userId !== request.authUser.userId) {
    return reply.status(404).send({
      success: false,
      error: { code: 'SCAN_NOT_FOUND', message: 'Scan not found or expired', statusCode: 404 },
    });
  }
  job = await reapIfOrphaned(job);
  return reply.send({ success: true, data: await viewOf(job, true) });
}

// GET /:storeId/purchases/scan-bill  — this user's recent scans in this store
export async function listBillScans(
  request: FastifyRequest<{ Params: { storeId: string } }>,
  reply:   FastifyReply,
) {
  const ids  = await redis.lrange(userKey(request.storeId, request.authUser.userId), 0, 19);
  const jobs: ScanJob[] = [];
  for (const id of ids) {
    let j = await loadJob(id);
    if (!j) continue;
    j = await reapIfOrphaned(j);
    jobs.push(j);
  }
  jobs.sort((a, b) => b.createdAt - a.createdAt);
  const data = await Promise.all(jobs.map((j) => viewOf(j, false)));
  return reply.send({ success: true, data });
}

// DELETE /:storeId/purchases/scan-bill/:jobId  — cancel a queued or running scan
export async function cancelBillScan(
  request: FastifyRequest<{ Params: { storeId: string; jobId: string } }>,
  reply:   FastifyReply,
) {
  const job = await loadJob(request.params.jobId);
  if (!job || job.storeId !== request.storeId || job.userId !== request.authUser.userId) {
    return reply.status(404).send({
      success: false,
      error: { code: 'SCAN_NOT_FOUND', message: 'Scan not found or expired', statusCode: 404 },
    });
  }
  if (job.status === 'queued') {
    await redis.lrem(QUEUE_KEY, 0, job.jobId);
    job.status     = 'failed';
    job.finishedAt = Date.now();
    job.error      = { code: 'CANCELLED', message: 'Scan cancelled' };
    await saveJob(job);
    await releaseActive(job);
  } else if (job.status === 'running') {
    await redis.set(cancelKey(job.jobId), '1', 'EX', 600); // worker aborts the AI call
  }
  return reply.send({ success: true, data: await viewOf((await loadJob(job.jobId)) ?? job, false) });
}

// POST /:storeId/purchases/scan-bill/:jobId/retry  — user-initiated; reuses the stored image
export async function retryBillScan(
  request: FastifyRequest<{ Params: { storeId: string; jobId: string } }>,
  reply:   FastifyReply,
) {
  const job = await loadJob(request.params.jobId);
  if (!job || job.storeId !== request.storeId || job.userId !== request.authUser.userId) {
    return reply.status(404).send({
      success: false,
      error: { code: 'SCAN_NOT_FOUND', message: 'Scan not found or expired', statusCode: 404 },
    });
  }
  if (job.status !== 'failed') {
    return reply.status(409).send({
      success: false,
      error: { code: 'SCAN_NOT_FAILED', message: 'Only a failed scan can be retried', statusCode: 409 },
    });
  }
  try { await fs.access(job.imagePath); } catch {
    return reply.status(410).send({
      success: false,
      error: { code: 'SCAN_IMAGE_GONE', message: 'The bill image has expired. Please scan the bill again.', statusCode: 410 },
    });
  }
  const created = await createJob(request.storeId, request.authUser.userId, job.imagePath, job.mimeType);
  if (!created.existing && job.mode) {
    const nj = await loadJob(created.jobId);
    if (nj) { nj.mode = job.mode; await saveJob(nj); }
  }
  return reply.status(202).send({ success: true, data: created });
}

// ── Worker: one scan at a time ─────────────────────────────────

let busy = false;
let started = false;

export function startBillScanWorker(): void {
  if (started) return;
  started = true;
  setInterval(() => { void tick(); }, 1000).unref();
  setInterval(() => { void cleanupImages(); }, 10 * 60 * 1000).unref();
  void cleanupImages();
  logger.info('Bill scan worker started');
}

async function tick(): Promise<void> {
  if (busy) return;
  busy = true;
  try {
    if ((await redis.llen(QUEUE_KEY)) === 0) return;
    // Lock keeps two server processes from scanning at once.
    const got = await redis.set(LOCK_KEY, String(process.pid), 'EX', LOCK_TTL_SEC, 'NX');
    if (!got) return;
    const beat = setInterval(() => { void redis.expire(LOCK_KEY, LOCK_TTL_SEC); }, 30_000);
    try {
      const jobId = await redis.lpop(QUEUE_KEY);
      if (!jobId) return;
      const job = await loadJob(jobId);
      if (job && job.status === 'queued') await processJob(job);
    } finally {
      clearInterval(beat);
      await redis.del(LOCK_KEY);
    }
  } catch (err) {
    logger.error({ err }, 'Bill scan worker tick failed');
  } finally {
    busy = false;
  }
}

async function processJob(job: ScanJob): Promise<void> {
  const AI_URL = process.env.MOONDREAM_SERVER_URL ?? 'http://localhost:8001';
  const t0 = Date.now();
  job.status    = 'running';
  job.startedAt = t0;
  await saveJob(job);

  const ac = new AbortController();
  let abortReason: 'cancel' | 'timeout' | null = null;
  const timeout = setTimeout(() => { abortReason = 'timeout'; ac.abort(); }, SCAN_TIMEOUT_MS);
  const cancelWatch = setInterval(() => {
    void redis.exists(cancelKey(job.jobId)).then((e) => {
      if (e) { abortReason = 'cancel'; ac.abort(); }
    });
  }, 2000);

  try {
    const store = await prisma.store.findUnique({
      where:  { storeId: job.storeId },
      select: { industryType: true },
    });
    const image = await fs.readFile(job.imagePath);
    const form  = new FormData();
    form.append('file', new Blob([image], { type: job.mimeType }), path.basename(job.imagePath));
    if (store?.industryType) form.append('industry', String(store.industryType));
    if (job.mode)            form.append('mode', job.mode);

    // Aborting this fetch closes the connection; vision_server then stops the Ollama call.
    const resp = await fetch(`${AI_URL}/extract-bill-ocr`, {
      method: 'POST', body: form, signal: ac.signal,
    });
    if (!resp.ok) {
      const errText = await resp.text().catch(() => '');
      throw Object.assign(new Error(`AI service HTTP ${resp.status}: ${errText.slice(0, 200)}`), { aiHttp: resp.status });
    }
    const envelope = (await resp.json()) as Record<string, unknown>;
    if (!envelope['success']) {
      const why = (envelope['_error'] ?? envelope['_parse_error'] ?? 'unknown') as string;
      throw Object.assign(new Error(`AI could not read the bill: ${why}`), { aiParse: true });
    }
    const billData = (envelope['data'] as Record<string, unknown>) ?? {};
    job.mode   = (envelope['mode'] as string | undefined) ?? job.mode;
    job.result = {
      ...(await enrichBill(job.storeId, billData)),
      aiSeconds: envelope['seconds'] ?? null,
      aiMode:    envelope['mode'] ?? null,
    };
    job.status = 'done';
    logger.info({
      jobId: job.jobId, mode: job.mode, aiSeconds: envelope['seconds'],
      totalSeconds: Math.round((Date.now() - t0) / 100) / 10,
      outputTokens: envelope['output_tokens'],
    }, 'bill scan done');
  } catch (err: any) {
    job.status = 'failed';
    if (abortReason === 'cancel') {
      job.error = { code: 'CANCELLED', message: 'Scan cancelled' };
    } else if (abortReason === 'timeout') {
      job.error = { code: 'AI_TIMEOUT', message: 'Reading the bill took too long. Please try again.' };
    } else if (err?.aiParse) {
      job.error = { code: 'AI_PARSE_FAILED', message: 'The bill could not be read. Try a clearer photo.' };
    } else if (err?.aiHttp) {
      job.error = { code: 'AI_SERVICE_ERROR', message: 'The bill reader returned an error. Please try again.' };
    } else {
      job.error = { code: 'AI_SERVICE_UNAVAILABLE', message: 'The AI bill reader is offline. Please try again later.' };
    }
    logger.warn({ err: String(err), jobId: job.jobId, code: job.error.code }, 'bill scan failed');
  } finally {
    clearTimeout(timeout);
    clearInterval(cancelWatch);
    job.finishedAt = Date.now();
    await saveJob(job);
    await redis.del(cancelKey(job.jobId));
    await releaseActive(job);
  }
}

async function cleanupImages(): Promise<void> {
  try {
    const dir = scanDir();
    const cutoff = Date.now() - JOB_TTL_SEC * 1000;
    for (const f of await fs.readdir(dir)) {
      const p = path.join(dir, f);
      const st = await fs.stat(p);
      if (st.mtimeMs < cutoff) await fs.unlink(p);
    }
  } catch {
    // directory may not exist yet
  }
}

// ── Product matching + response shaping ────────────────────────

async function enrichBill(storeId: string, billData: Record<string, unknown>) {
  const rawItems = (billData['items'] as unknown[]) ?? [];

  const enrichedItems = await Promise.all(
    rawItems.map(async (rawItem: unknown) => {
      const item   = rawItem as Record<string, unknown>;
      const name   = String(item['name'] ?? '').trim();
      let matchedProduct: object | null = null;

      if (name.length >= 2) {
        try {
          const hits = await tsSearchProducts(storeId, name, 3);
          if (hits.length > 0) {
            const topHit = (hits[0] as any);
            const doc = topHit.document as Record<string, unknown>;
            const variant = await prisma.productVariant.findFirst({
              where:  { productId: doc['productId'] as string, isActive: true },
              select: { variantId: true },
            });
            const inv = variant
              ? await prisma.inventory.findFirst({
                  where:  { variantId: variant.variantId, storeId },
                  select: { quantity: true },
                })
              : null;
            matchedProduct = {
              productId:       doc['productId'],
              variantId:       variant?.variantId ?? null,
              name:            doc['name'],
              internalSku:     doc['internalSku'],
              sellingPrice:    doc['sellingPrice'],
              existingStock:   inv ? Number(inv.quantity) : 0,
              matchConfidence: Number((topHit.text_match_info?.score ?? 0.8)),
            };
          }
        } catch {
          // Typesense unavailable — fallback to Prisma ILIKE
          try {
            const prod = await (prisma as any).product.findFirst({
              where: { storeId, name: { contains: name, mode: 'insensitive' }, isActive: true },
              include: {
                variants: { where: { isActive: true }, take: 1, select: { variantId: true } },
              },
            });
            if (prod) {
              const variantId = prod.variants[0]?.variantId ?? null;
              const inv = variantId
                ? await prisma.inventory.findFirst({
                    where:  { variantId, storeId },
                    select: { quantity: true },
                  })
                : null;
              matchedProduct = {
                productId:       prod.productId,
                variantId,
                name:            prod.name,
                internalSku:     prod.internalSku,
                sellingPrice:    Number(prod.sellingPrice),
                existingStock:   inv ? Number(inv.quantity) : 0,
                matchConfidence: 0.75,
              };
            }
          } catch {
            // Match failed — return null, user will create manually
          }
        }
      }

      return {
        name:         name,
        quantity:     Number(item['quantity'] ?? 1),
        unit:         String(item['unit']     ?? 'PCS'),
        rate:         Number(item['rate']     ?? 0),
        amount:       Number(item['amount']   ?? 0),
        batchNumber:  (item['batch_number']   as string | null) ?? null,
        expiryDate:   (item['expiry_date']    as string | null) ?? null,
        factoryCode:  (item['factory_code']   as string | null) ?? null,
        gstRate:      item['gst_rate']  != null ? Number(item['gst_rate'])  : null,
        hsnCode:      (item['hsn_code']       as string | null) ?? null,
        matchedProduct,
      };
    }),
  );

  return {
    vendorName:  String(billData['vendor_name']  ?? ''),
    vendorGstin: billData['vendor_gstin'] != null
                   ? String(billData['vendor_gstin']) : null,
    vendorFssai: billData['fssai_no'] != null
                   ? String(billData['fssai_no']) : null,
    billDate:    String(billData['bill_date']     ?? ''),
    billNumber:  String(billData['bill_number']   ?? ''),
    totalAmount: Number(billData['total_amount']  ?? 0),
    gstTotal:    billData['gst_total'] != null
                   ? Number(billData['gst_total']) : null,
    items:       enrichedItems,
  };
}
