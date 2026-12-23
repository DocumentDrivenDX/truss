// ADR-006
export type ExactIntegerToken = {readonly integerToken:string;readonly decimalToken?:never};
export type ExactDecimalToken = {readonly decimalToken:string;readonly integerToken?:never};
export type ExactNumericToken = ExactIntegerToken | ExactDecimalToken;
export type NumericInput = number | bigint | ExactNumericToken;
export type NumericReadValue = ExactNumericToken;
export interface LosslessNumericNumberView {
 readonly original:ExactNumericToken;
 readonly value:number;
}
export type NumericInputOrigin = 'number' | 'bigint' | 'exact_token';
