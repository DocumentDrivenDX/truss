// CONTRACT-006
// CONTRACT-007
import type {ProfilePin} from './truss-acceptance-input-v0.1';
import type {ApplicationProofSubmission,ApplicationProofAssessment,VerifiedApplication} from './truss-feed-worker-v0.1';
export interface HostFeedProofVerifier {
 readonly verifierProfile:ProfilePin;
 readonly downstreamProfile:ProfilePin;
 readonly registrationIdentity:string;
 assess(submission:ApplicationProofSubmission):Promise<ApplicationProofAssessment>;
 recognizes(application:VerifiedApplication):boolean;
}
export interface FeedProofVerifierRegistration {
 readonly capabilityProfile:ProfilePin;
 readonly verifier:HostFeedProofVerifier;
}
