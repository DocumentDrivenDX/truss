// CONTRACT-007
import type {ExactArtifact, ProfilePin} from './truss-acceptance-input-v0.1';
import type {TransactionHandle} from './truss-execution-v0.1';
import type {ReferenceAssembly} from './truss-reference-assembly-v0.1';
declare const operationAttemptBrand: unique symbol;
export interface OperationAttempt {readonly [operationAttemptBrand]:true;}
declare const operationLeaseBrand: unique symbol;
export interface OperationLease {readonly [operationLeaseBrand]:true;}
export interface OperationArbitrationConfiguration {
 readonly interfaceVersion:'truss-operation-arbitration/0.1.0';
 readonly registryProfile:ProfilePin;
 readonly hostCoordinationProfile:ProfilePin;
 readonly recoveryProfile:ProfilePin;
 readonly resourceProfile:ProfilePin;
 readonly originalComposition:ExactArtifact;
}
export type OperationAdmissionResult =
 {readonly status:'admitted';readonly lease:OperationLease} |
 {readonly status:'refused';readonly reason:'busy'|'invalid_transaction'|'unsupported_profile'|'disposed'|'integrity'|'resource';readonly lease?:never} |
 {readonly status:'unresolved';readonly recoveryReferences:readonly [string,...string[]];readonly lease?:never};
export type OperationPreparationResult =
 {readonly status:'prepared';readonly attempt:OperationAttempt} |
 {readonly status:'refused';readonly reason:'invalid_transaction'|'unsupported_profile'|'disposed'|'integrity'|'resource';readonly attempt?:never};
export type OperationAbandonResult =
 {readonly status:'abandoned'} |
 {readonly status:'not_abandoned';readonly reason:'already_decided'|'foreign_attempt'|'integrity'};
export type OperationReleaseResult =
 {readonly status:'released'} |
 {readonly status:'unresolved';readonly recoveryReferences:readonly [string,...string[]]};
export interface HostOperationArbitration {
 readonly configuration:OperationArbitrationConfiguration;
 prepare(assembly:ReferenceAssembly,transaction:TransactionHandle):OperationPreparationResult;
 acquire(attempt:OperationAttempt):Promise<OperationAdmissionResult>;
 observe(attempt:OperationAttempt):Promise<OperationAdmissionResult>;
 abandonPrepared(attempt:OperationAttempt):OperationAbandonResult;
 release(lease:OperationLease,originalCompletion:ExactArtifact):Promise<OperationReleaseResult>;
 closeAdmission(assembly:ReferenceAssembly):void;
}
declare const operationRegistrationBrand:unique symbol;
export interface OperationArbitrationRegistration {readonly [operationRegistrationBrand]:true;}
export type OperationArbitrationRegistrationResult =
 {readonly status:'registered';readonly registration:OperationArbitrationRegistration} |
 {readonly status:'error';readonly reason:'disposed'|'unsupported_profile'|'incompatible_service'|'already_registered'|'resource'};
export declare function registerOperationArbitration(assembly:ReferenceAssembly,
 configuration:OperationArbitrationConfiguration,originalService:HostOperationArbitration):OperationArbitrationRegistrationResult;
