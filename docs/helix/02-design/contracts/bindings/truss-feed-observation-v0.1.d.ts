// CONTRACT-006
export interface FeedContext {
  readonly sourceEpoch: string;
  readonly feedProfile: string;
  readonly scopeIdentity: string;
}
export interface JournalPosition {
  readonly xid: string;
  readonly seq: string;
}
export interface JournalCheckpoint {
  readonly domain: 'journal-only';
  readonly context: FeedContext;
  readonly position: JournalPosition;
}
export type Backlog = {
  readonly state: 'present';
  readonly oldestWriteAt: string;
  readonly ageNanoseconds: string;
} | {
  readonly state: 'empty';
  readonly ageNanoseconds: '0';
  readonly oldestWriteAt?: never;
} | {
  readonly state: 'unavailable';
  readonly reason: 'scope' | 'retention' | 'epoch' | 'observation' | 'clock';
  readonly oldestWriteAt?: never;
  readonly ageNanoseconds?: never;
};
export interface JournalFreshness {
  readonly interfaceVersion: 'truss-feed-observation/0.1.0';
  readonly checkpoint: JournalCheckpoint;
  readonly checkpointUpdatedAt: string;
  readonly observedAt: string;
  readonly safeWatermarkXid: string;
  readonly publishable: Backlog;
  readonly held: Backlog;
  readonly limitations: readonly string[];
}
export type CheckpointAssessment = {
  readonly outcome: 'advanced' | 'equal';
  readonly checkpoint: JournalCheckpoint;
} | {
  readonly outcome: 'conflict';
  readonly current: JournalCheckpoint;
} | {
  readonly outcome: 'unavailable';
  readonly reason: 'authorization' | 'epoch' | 'profile' | 'retention' | 'observation';
  readonly current?: never;
};
