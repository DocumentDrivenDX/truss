// CONTRACT-009
import type {ProfilePin,ExactArtifact} from './truss-acceptance-input-v0.1';
import type {CapturedDataCaller} from './truss-authority-coordinator-v0.1';
declare const requestNamespaceGrant:unique symbol;
export type RequestNamespaceGrant={
 readonly [requestNamespaceGrant]:true;
 readonly caller:CapturedDataCaller;readonly authorizedScopeIdentity:string;
 readonly namespaceProfile:ProfilePin;readonly generation:string;
 readonly originalAdmission:ExactArtifact;
 readonly lookupAllowed:boolean;readonly replayAllowed:boolean;
} & ({readonly state:'active';readonly newRequestsAllowed:boolean} |
 {readonly state:'retired';readonly newRequestsAllowed:false});
export type RequestNamespaceAdmission={readonly outcome:'admitted';readonly grant:RequestNamespaceGrant} |
 {readonly outcome:'unavailable';readonly reason:'authority'|'context'|'profile'|'observation'|'resource';readonly grant?:never};
export interface HostRequestNamespaceAuthority {
 readonly profile:ProfilePin;
 admit(caller:CapturedDataCaller,assertedScopeIdentity:string):Promise<RequestNamespaceAdmission>;
 recognizes(grant:RequestNamespaceGrant):boolean;
 validate(grant:RequestNamespaceGrant):Promise<{readonly outcome:'current'} | {readonly outcome:'unavailable'}>;
}
