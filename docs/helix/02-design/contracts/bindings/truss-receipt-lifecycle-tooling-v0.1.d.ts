// CONTRACT-007
// CONTRACT-009
import type {ProfilePin,ExactArtifact} from './truss-acceptance-input-v0.1';
import type {CapabilitySelection} from './truss-capability-readiness-v0.1';
import type {ReferenceAssembly} from './truss-reference-assembly-v0.1';
import type {ReceiptProtectionTooling} from './truss-receipt-protection-tooling-v0.1';
import type {ReceiptObservationCoordinatorRegistration} from './truss-receipt-observation-coordinator-v0.1';
import type {ReceiptExpiryTooling} from './truss-receipt-expiry-tooling-v0.1';
export interface ReceiptLifecycleConfiguration {
 readonly interfaceVersion:'truss-receipt-lifecycle-tooling/0.1.0';
 readonly selection:CapabilitySelection & {readonly family:'group'};
 readonly lifecycleProfile:ProfilePin;readonly clockProfile:ProfilePin;readonly retentionProfile:ProfilePin;
 readonly composition:ExactArtifact;
 readonly observationProfile:ProfilePin;
 readonly observationBinding:{readonly mode:'writable'} | {readonly mode:'coordinated_read_only';readonly registration:ReceiptObservationCoordinatorRegistration};
}
export interface ReceiptLifecycleTooling {
 readonly configuration:ReceiptLifecycleConfiguration;
 readonly protection:ReceiptProtectionTooling;
 readonly expiry:ReceiptExpiryTooling;
}
export type ReceiptLifecycleConstructionResult={readonly status:'ok';readonly value:ReceiptLifecycleTooling} |
 {readonly status:'error';readonly code:'disposed'|'unsupported_profile'|'incompatible_selection'|'missing_service';readonly value?:never};
export declare function createReceiptLifecycleTooling(assembly:ReferenceAssembly,configuration:ReceiptLifecycleConfiguration):ReceiptLifecycleConstructionResult;
