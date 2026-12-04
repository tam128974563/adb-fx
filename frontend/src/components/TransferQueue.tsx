import { useState } from 'react';
import {
  Upload,
  Download,
  X,
  StopCircle,
  CheckCircle,
  AlertCircle,
  Clock,
  ChevronDown,
  ChevronUp,
  Trash2,
  RotateCcw,
  File as FileIcon,
} from 'lucide-react';
import styles from './TransferQueue.module.css';
import { formatSpeed } from '../utils/formatSpeed';
import { formatBytes } from '../utils/formatBytes';
import { SpeedGraph } from './SpeedGraph';

export type TransferDirection = 'push' | 'pull' | 'delete';
export type TransferStatus = 'queued' | 'active' | 'completed' | 'failed' | 'cancelled';

export interface TransferItem {
  id: string;
  transferId: string;
  fileName: string;
  direction: TransferDirection;
  status: TransferStatus;
  progress: number; // 0-100
  speedBps: number; // bytes per second
  filesCompleted?: number;
  filesTotal?: number;
  currentFile?: string; // file being copied right now (inside a folder or bulk transfer)
  bytesTransferred?: number;
  totalSize?: number;
  /** Current attempt (shown when a failed transfer is being retried) */
  attempt?: number;
  maxAttempts?: number;
  /** Bytes that were already there from an earlier, interrupted attempt */
  resumedFrom?: number;
  /** Interrupted before this page loaded (partial file kept on disk/device) */
  interrupted?: boolean;
  /** Re-attached transfer whose backend stopped answering (may come back) */
  lost?: boolean;
  error?: string;
  onCancel?: () => void;
  /** Run the transfer again; single files continue from their partial file */
  onRetry?: () => void;
  /** Delete the partial file of an interrupted transfer */
  onDiscard?: () => void;
}

/** Turn low-level fetch errors into something a person can act on */
function friendlyError(error: string): string {
  if (/failed to fetch|networkerror|load failed/i.test(error)) {
    return "Lost connection to the app's backend (was it closed or restarted?). Click Retry — single files continue where they stopped.";
  }
  return error;
}

interface TransferQueueProps {
  transfers: TransferItem[];
  speedHistory?: { time: number; speed: number }[];
  onDismiss: (id: string) => void;
  onClearCompleted: () => void;
}

export function TransferQueue({ transfers, speedHistory = [], onDismiss, onClearCompleted }: TransferQueueProps) {
  const [collapsed, setCollapsed] = useState(false);

  if (transfers.length === 0) return null;

  const activeCount = transfers.filter((t) => t.status === 'active').length;
  const queuedCount = transfers.filter((t) => t.status === 'queued').length;
  const completedCount = transfers.filter((t) => t.status !== 'active' && t.status !== 'queued').length;

  return (
    <div className={styles.panel}>
      {/* Header bar — always visible */}
      <button className={styles.header} onClick={() => setCollapsed((c) => !c)}>
        <span className={styles.headerTitle}>
          Transfers
          {activeCount > 0 && (
            <span className={styles.badge}>{activeCount} active</span>
          )}
          {queuedCount > 0 && (
            <span className={styles.badgeQueued}>{queuedCount} queued</span>
          )}
        </span>
        <span className={styles.headerActions}>
          {completedCount > 0 && (
            <span
              className={styles.clearBtn}
              role="button"
              onClick={(e) => {
                e.stopPropagation();
                onClearCompleted();
              }}
              title="Clear completed"
            >
              <Trash2 size={14} />
            </span>
          )}
          {collapsed ? <ChevronUp size={16} /> : <ChevronDown size={16} />}
        </span>
      </button>

      {/* Speed graph + transfer list */}
      {!collapsed && (
        <>
          {speedHistory.length > 1 && activeCount > 0 && (
            <SpeedGraph data={speedHistory} />
          )}
          <div className={styles.list}>
          {transfers.map((t) => (
            <div key={t.id} className={`${styles.item} ${styles[t.status]}`}>
              {/* Icon */}
              <span className={styles.icon}>
                {t.status === 'completed' ? (
                  <CheckCircle size={16} />
                ) : t.status === 'failed' ? (
                  <AlertCircle size={16} />
                ) : t.status === 'queued' ? (
                  <Clock size={16} />
                ) : t.direction === 'delete' ? (
                  <Trash2 size={16} />
                ) : t.direction === 'push' ? (
                  <Upload size={16} />
                ) : (
                  <Download size={16} />
                )}
              </span>

              {/* Info + progress */}
              <div className={styles.info}>
                <span className={styles.name} title={t.fileName}>
                  {t.fileName}
                </span>
                {t.status === 'active' && t.direction === 'delete' && (
                  <div className={styles.progressBar}>
                    {t.progress > 0 ? (
                      <div
                        className={styles.progressFill}
                        style={{ width: `${t.progress}%` }}
                      />
                    ) : (
                      <div className={`${styles.progressFill} ${styles.indeterminate}`} />
                    )}
                  </div>
                )}
                {t.status === 'active' && t.direction !== 'delete' && (
                  <>
                    <div className={styles.progressBar}>
                      <div
                        className={styles.progressFill}
                        style={{ width: `${t.progress}%` }}
                      />
                    </div>
                    {t.currentFile && t.currentFile !== t.fileName && (
                      <span className={styles.currentFile} title={t.currentFile}>
                        <FileIcon size={11} />
                        <span className={styles.currentFileName}>{t.currentFile}</span>
                      </span>
                    )}
                    {(t.filesTotal != null && t.filesTotal > 0) || (t.totalSize ?? 0) > 0 ? (
                      <span className={styles.fileCount}>
                        {t.filesTotal != null && t.filesTotal > 0
                          ? `${t.filesCompleted ?? 0} of ${t.filesTotal} files`
                          : `${formatBytes(t.bytesTransferred ?? 0)} of ${formatBytes(t.totalSize ?? 0)}`}
                      </span>
                    ) : null}
                    {t.resumedFrom != null && t.resumedFrom > 0 && (
                      <span className={styles.resumed}>
                        Resumed from {formatBytes(t.resumedFrom)}
                      </span>
                    )}
                    {t.attempt != null && t.attempt > 1 && (
                      <span className={styles.retrying}>
                        Connection problem — retrying (attempt {t.attempt} of {t.maxAttempts ?? t.attempt}), resuming where it stopped
                      </span>
                    )}
                  </>
                )}
                {t.status === 'failed' && t.error && (
                  <span className={t.interrupted ? styles.interrupted : styles.error}>{friendlyError(t.error)}</span>
                )}
                {t.status === 'cancelled' && (
                  <span className={styles.cancelled}>Cancelled</span>
                )}
                {t.status === 'queued' && (
                  <span className={styles.queued}>Queued</span>
                )}
              </div>

              {/* Speed + percentage for active */}
              {t.status === 'active' && (
                <span className={styles.stats}>
                  {t.speedBps > 0 && (
                    <span className={styles.speed}>{formatSpeed(t.speedBps)}</span>
                  )}
                  <span className={styles.pct}>{Math.round(t.progress)}%</span>
                </span>
              )}

              {/* Cancel / dismiss */}
              {t.status === 'active' && t.onCancel ? (
                <button
                  className={styles.cancelBtn}
                  onClick={() => t.onCancel?.()}
                  title="Cancel transfer"
                >
                  <StopCircle size={16} />
                </button>
              ) : t.status !== 'active' && t.status !== 'queued' ? (
                <span className={styles.itemActions}>
                  {(t.status === 'failed' || t.status === 'cancelled') && t.onRetry && (
                    <button
                      className={styles.retryBtn}
                      onClick={() => t.onRetry?.()}
                      title={t.interrupted ? 'Resume from the partial file' : 'Try again'}
                    >
                      <RotateCcw size={13} />
                      <span>{t.interrupted ? 'Resume' : 'Retry'}</span>
                    </button>
                  )}
                  {t.onDiscard && (
                    <button
                      className={styles.dismissBtn}
                      onClick={() => t.onDiscard?.()}
                      title="Discard — delete the partial file"
                    >
                      <Trash2 size={13} />
                    </button>
                  )}
                  <button
                    className={styles.dismissBtn}
                    onClick={() => onDismiss(t.id)}
                    title={t.interrupted ? 'Hide (it will show again after a refresh)' : 'Dismiss'}
                  >
                    <X size={14} />
                  </button>
                </span>
              ) : null}
            </div>
          ))}
        </div>
        </>
      )}
    </div>
  );
}
