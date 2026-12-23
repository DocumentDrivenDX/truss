// CONTRACT-003
import type {AcceptanceInput,ExactArtifact,ProfilePin} from './truss-acceptance-input-v0.1';
export type OriginalAcceptanceInputSource = {
 readonly representation:'raw-json-transport';
 readonly artifact:ExactArtifact;
 readonly decoderProfile:ProfilePin;
} | {
 readonly representation:'canonical-tree-utf8';
 readonly artifact:ExactArtifact;
 readonly canonicalProfile:'truss-canonical/0.1.0';
} | {
 readonly representation:'framed-fingerprint-preimage';
 readonly artifact:ExactArtifact;
 readonly canonicalProfile:'truss-canonical/0.1.0';
 readonly domain:'truss-acceptance-input/0.1.0';
};
declare const originalInputCustody:unique symbol;
declare const originalInputAccount:unique symbol;
export interface OriginalAcceptanceInputCustody {
 readonly [originalInputCustody]:true;
}
export interface OriginalAcceptanceInputAccount {
 readonly [originalInputAccount]:true;
}
export interface AcceptanceInputProducerRequest {
 readonly source:OriginalAcceptanceInputSource;
 readonly custody:OriginalAcceptanceInputCustody;
 readonly account:OriginalAcceptanceInputAccount;
 readonly installedInputProfile:ProfilePin;
}
declare const admittedOriginalInput:unique symbol;
export interface AdmittedOriginalAcceptanceInput {
 readonly [admittedOriginalInput]:true;
 readonly source:OriginalAcceptanceInputSource;
 readonly input:AcceptanceInput;
 readonly canonicalTree:ExactArtifact;
 readonly framedPreimage:ExactArtifact;
 readonly canonicalProfile:'truss-canonical/0.1.0';
 readonly domain:'truss-acceptance-input/0.1.0';
 readonly installedInputProfile:ProfilePin;
}
export type AcceptanceInputProducerResult = {
 readonly status:'admitted';readonly original:AdmittedOriginalAcceptanceInput;
} | {
 readonly status:'refused';
 readonly reason:'invalid_source'|'invalid_input'|'artifact_integrity'|'unsupported_representation'|'unsupported_profile'|'custody'|'resource';
};
export interface RegisteredAcceptanceInputProducer {
 produce(request:AcceptanceInputProducerRequest):AcceptanceInputProducerResult;
}
