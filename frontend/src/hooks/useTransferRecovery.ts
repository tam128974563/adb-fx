import { useEffect, useRef } from 'react';
import type { Dispatch, SetStateAction } from 'react';
import { fileApi } from '../services/api';
import type { TransferItem } from '../components/TransferQueue';
import type { InterruptedTransfer, ServerTransfer } from '../types';
import { formatBytes } from '../utils/formatBytes';

interface Options {
  deviceId: string | null;
  setTransfers: Dispatch<SetStateAction<TransferItem[]>>;
  cancelTransfer: (deviceId: string, transferId: string, itemId: string) => void;
  /** Start a fresh push/pull for an interrupted transfer (the backend resumes from its part file) */
  resume: (deviceId: string, t: InterruptedTransfer) => void;
  /** Called when a re-attached transfer finishes */
  onFinished: () => void;
}

const POLL_MS = 1000;

function fromServer(t: ServerTransfer): Partial<TransferItem> {
  return {
    progress: t.progress ?? 0,
    speedBps: t.speed_bps ?? 0,
    bytesTransferred: t.bytes_transferred ?? undefined,
    totalSize: t.total_size ?? undefined,
    currentFile: t.current_file ?? undefined,
    filesCompleted: t.files_completed ?? undefined,
    filesTotal: t.files_total ?? undefined,
    attempt: t.attempt,
    maxAttempts: t.max_attempts,
    resumedFrom: t.resumed_from || undefined,
  };
}

/**
 * The transfer queue lives in this page, so a refresh used to lose it even
 * though the backend kept copying. On load (and device change) this asks the
 * backend what it is doing and:
 *   - re-attaches to transfers still running (progress bar + cancel), polling
 *     until they finish
 *   - lists interrupted transfers whose partial file was kept, with Resume /
 *     Discard
 */
export function useTransferRecovery({ deviceId, setTransfers, cancelTransfer, resume, onFinished }: Options) {
  const watched = useRef<Set<string>>(new Set());
  const latest = useRef({ cancelTransfer, resume, onFinished });
  latest.current = { cancelTransfer, resume, onFinished };

  useEffect(() => {
    if (!deviceId) return;
    let stopped = false;
    watched.current = new Set();

    let failures = 0;
    const sync = async (initial: boolean) => {
      let data;
      try {
        data = await fileApi.listTransfers(deviceId);
        failures = 0;
      } catch {
        // Backend unreachable. After a few misses, say so instead of leaving a
        // frozen progress bar; keep watching so we notice when it comes back.
        failures += 1;
        if (!stopped && failures === 3) {
          setTransfers((prev) =>
            prev.map((item) =>
              watched.current.has(item.transferId) && item.status === 'active'
                ? {
                    ...item, status: 'failed', speedBps: 0, onCancel: undefined, lost: true,
                    error: "Lost connection to the app's backend — waiting for it to come back…",
                  }
                : item
            )
          );
        }
        return;
      }
      if (stopped) return;

      // A watched transfer the backend no longer knows about means the backend
      // restarted mid-transfer: drop it and show it as interrupted (Resume).
      const gone = [...watched.current].filter((tid) => !data.transfers.some((t) => t.transfer_id === tid));
      if (gone.length) {
        gone.forEach((tid) => watched.current.delete(tid));
        setTransfers((prev) => prev.filter((t) => !gone.includes(t.transferId)));
        if (!initial) {
          sync(true);
          return;
        }
      }
      const byId = new Map(data.transfers.map((t) => [t.transfer_id, t]));

      setTransfers((prev) => {
        let next = prev;
        const known = new Set(prev.map((t) => t.transferId));

        // Re-attach to running transfers this page doesn't know about
        if (initial) {
          const added: TransferItem[] = [];
          for (const t of data.transfers) {
            if (t.status !== 'active' || known.has(t.transfer_id)) continue;
            const id = `srv-${t.transfer_id}`;
            watched.current.add(t.transfer_id);
            added.push({
              id,
              transferId: t.transfer_id,
              fileName: t.name,
              direction: t.direction,
              status: 'active',
              ...fromServer(t),
              progress: t.progress ?? 0,
              speedBps: t.speed_bps ?? 0,
              onCancel: () => latest.current.cancelTransfer(deviceId, t.transfer_id, id),
            });
          }
          const knownInterrupted = new Set(prev.map((t) => t.id));
          for (const it of data.interrupted) {
            const id = `int-${it.ticket}`;
            if (knownInterrupted.has(id)) continue;
            added.push({
              id,
              transferId: '',
              fileName: it.name,
              direction: it.direction,
              status: 'failed',
              interrupted: true,
              progress: it.total_size ? (it.bytes_done / it.total_size) * 100 : 0,
              speedBps: 0,
              bytesTransferred: it.bytes_done,
              totalSize: it.total_size,
              error: `Stopped at ${formatBytes(it.bytes_done)} of ${formatBytes(it.total_size)} — the partial file is kept, so Resume continues from there.`,
              onRetry: () => {
                setTransfers((p) => p.filter((x) => x.id !== id));
                latest.current.resume(deviceId, it);
              },
              onDiscard: () => {
                setTransfers((p) => p.filter((x) => x.id !== id));
                fileApi.discardInterrupted(deviceId, it.ticket).catch(() => {});
              },
            });
          }
          if (added.length) next = [...prev, ...added];
        }

        // Update re-attached transfers from the backend's live view
        let finished = false;
        next = next.map((item) => {
          if (!watched.current.has(item.transferId)) return item;
          if (item.status !== 'active' && !item.lost) return item;
          const t = byId.get(item.transferId);
          if (!t) return item;
          if (t.status === 'active') {
            // still running (back after a brief connection loss)
            return { ...item, ...fromServer(t), status: 'active', lost: undefined, error: undefined,
              onCancel: () => latest.current.cancelTransfer(deviceId, t.transfer_id, item.id) };
          }
          watched.current.delete(item.transferId);
          finished = true;
          return {
            ...item,
            status: t.status,
            progress: t.status === 'completed' ? 100 : item.progress,
            speedBps: 0,
            error: t.status === 'failed' ? (t.error ?? 'Transfer failed') : undefined,
            onCancel: undefined,
            lost: undefined,
          };
        });
        if (finished) setTimeout(() => latest.current.onFinished(), 0);
        return next;
      });
    };

    sync(true);
    const timer = setInterval(() => {
      if (watched.current.size > 0) sync(false);
    }, POLL_MS);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  }, [deviceId, setTransfers]);
}
