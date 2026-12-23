// CONTRACT-007
import type {ExactArtifact, ProfilePin} from './truss-acceptance-input-v0.1';
import type {CapabilitySelection} from './truss-capability-readiness-v0.1';
import type {Outcome, TransactionHandle} from './truss-execution-v0.1';
export interface CompiledExecutionRequest {
 readonly interfaceVersion:'truss-compiled-execution/0.1.0';
 readonly artifact:ExactArtifact;
 readonly bridgeProfile:ProfilePin;
}
export type CompiledExecutionResult = {
 readonly outcome:'executed';
 readonly artifactSha256:string;
 readonly bridgeProfile:ProfilePin;
 readonly result:ExactArtifact;
 readonly observation:ExactArtifact;
} | {
 readonly outcome:'refused';
 readonly reason:'artifact'|'profile'|'provenance'|'pins'|'obligation'|'authority'|'resource';
 readonly diagnosticProfile:ProfilePin;
 readonly diagnostic:ExactArtifact;
 readonly result?:never;
} ;
export interface CompiledExecutionCapability {
 readonly selection:CapabilitySelection & {readonly family:'weft_execution'};
 executeInTransaction(transaction:TransactionHandle,request:CompiledExecutionRequest):Promise<Outcome<CompiledExecutionResult>>;
}
export type CompiledExecutionCapabilityResult = {
 readonly status:'ok';readonly capability:CompiledExecutionCapability;
} | {readonly status:'unavailable';readonly reason:'selection'|'disposed'};
