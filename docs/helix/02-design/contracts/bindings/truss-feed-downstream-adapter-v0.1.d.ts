// CONTRACT-006
import type {ExactArtifact,ProfilePin} from './truss-acceptance-input-v0.1';
import type {WorkerInstallation} from './truss-feed-worker-v0.1';
import type {WorkerClaimObservation} from './truss-feed-worker-administration-v0.1';
export type CommittedWorkerClaim = Extract<WorkerClaimObservation,{readonly outcome:'current_committed'}>;
export type DownstreamInstallationResult = WorkerInstallation | {
 readonly outcome:'commit_unknown';
 readonly recoveryReference:string;
 readonly originalAttemptEvidence:ExactArtifact;
 readonly worker?:never;
 readonly downstreamApplied?:never;
 readonly installationEvidenceSha256?:never;
};
export interface HostFeedDownstreamAdapter {
 readonly downstreamIdentity:string;
 readonly downstreamProfile:ProfilePin;
 readonly installationProfile:ProfilePin;
 installGeneration(claim:CommittedWorkerClaim):Promise<DownstreamInstallationResult>;
 reconcileInstallation(recoveryReference:string):Promise<DownstreamInstallationResult>;
}
