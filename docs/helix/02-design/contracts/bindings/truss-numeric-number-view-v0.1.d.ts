import type {ExactNumericToken,LosslessNumericNumberView} from './truss-numeric-carriers-v0.1';
export type NumericNumberViewResult = {
 readonly status:'lossless';
 readonly view:LosslessNumericNumberView;
} | {
 readonly status:'refused';
 readonly reason:'invalid_token'|'lossy_number'|'nonfinite_number'|'unsupported_profile'|'resource_limited';
};
export declare function viewNumericAsNumber(input:ExactNumericToken):NumericNumberViewResult;
