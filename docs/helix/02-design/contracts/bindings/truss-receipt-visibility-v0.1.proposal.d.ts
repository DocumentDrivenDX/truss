import type {Outcome,TransactionHandle} from './truss-execution-v0.1';
import type {ProfilePin} from './truss-acceptance-input-v0.1';
export interface ReceiptVisibilityRequest {
 readonly interfaceVersion:'truss-receipt-visibility-request/0.1.0';
 readonly token:string;
 readonly consumerId?:string;
 readonly limits:Readonly<{
  tokenBytes:string; evidenceBytes:string;
 }>;
}
export type ReceiptVisibilityResult = Readonly<{
 interfaceVersion:'truss-receipt-visibility-result/0.1.0';
 outcome:'available';included:boolean;comparisonProfile:ProfilePin;
}> | Readonly<{
 interfaceVersion:'truss-receipt-visibility-result/0.1.0';
 outcome:'unavailable';
 reason:'authorization'|'epoch_profile'|'retention'|'observation_integrity'|'resource'|'invalid_token'|'invalid_consumer';
 included?:never;
}>;
export interface ReceiptVisibilityCapability {
 readonly comparisonProfile:ProfilePin;
 reachedInTransaction(transaction:TransactionHandle,request:ReceiptVisibilityRequest):Promise<Outcome<ReceiptVisibilityResult>>;
}
