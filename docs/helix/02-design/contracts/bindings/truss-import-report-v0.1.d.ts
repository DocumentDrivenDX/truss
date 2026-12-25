// CONTRACT-004
// CONTRACT-007
import type {ProfilePin} from './truss-acceptance-input-v0.1';
import type {TypedIdentity} from './truss-history-v0.1';
import type {SelectedMutationConfiguration} from './truss-mutation-configuration-v0.1';
interface IndexedOutcome { readonly inputIndex: string; readonly batchId: string }
export type ImportRecordOutcome = IndexedOutcome & ({
  readonly outcome: 'created'; readonly identity: TypedIdentity; readonly version: string;
} | {
  readonly outcome: 'skipped'; readonly reason: 'live_identity' | 'reserved_identity';
  readonly identity?: TypedIdentity;
} | {
  readonly outcome: 'rejected'; readonly code: string; readonly path?: string;
} | {
  readonly outcome: 'attempt_unknown'; readonly recoveryReference: string;
  readonly identity?: TypedIdentity;
});
interface Batch { readonly batchId: string; readonly inputIndices: readonly [string, ...string[]] }
export type ImportBatchDisposition = Batch & ({
  readonly disposition: 'committed'; readonly commitEvidenceSha256: string;
} | {
  readonly disposition: 'pending'; readonly hostTransactionId: string;
} | {
  readonly disposition: 'rolled_back'; readonly rollbackEvidenceSha256: string;
} | {
  readonly disposition: 'commit_unknown'; readonly recoveryReference: string;
} | {
  readonly disposition: 'transaction_unresolved'; readonly recoveryReference: string;
});
export interface ImportReport {
  readonly interfaceVersion: 'truss-import-report/0.1.0';
  readonly attemptId: string;
  readonly inputCount: string;
  readonly executedCatalogRevision: string;
  readonly importProfile: ProfilePin;
  readonly selectedConfiguration: SelectedMutationConfiguration;
  readonly inputSha256: string;
  readonly execution: 'engine_owned' | 'host_adopted' | 'outer_engine_scope';
  readonly status: 'processed' | 'interrupted';
  readonly outcomes: readonly ImportRecordOutcome[];
  readonly batches: readonly ImportBatchDisposition[];
  readonly unprocessedIndices: readonly string[];
  readonly counts: {
    readonly createdCommitted: string; readonly createdPending: string;
    readonly createdRolledBack: string; readonly createdCommitUnknown: string;
    readonly createdTransactionUnresolved: string; readonly attemptUnknown: string;
    readonly skipped: string; readonly rejected: string; readonly unprocessed: string;
  };
}
