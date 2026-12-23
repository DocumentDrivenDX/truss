// CONTRACT-007
// CONTRACT-001
declare const reservationBrand: unique symbol;
declare const issuedBrand: unique symbol;
declare const boundBrand: unique symbol;
declare const confirmedBrand: unique symbol;
declare const recoveryBrand: unique symbol;

export interface OperationControlReservation {
  readonly [reservationBrand]: true;
}
export interface IssuedOperationOrdinal {
  readonly [issuedBrand]: true;
  readonly ordinal: string;
}
export interface BoundOperationControl {
  readonly [boundBrand]: true;
  readonly ordinal: string;
}
export interface ConfirmedOperationControl {
  readonly [confirmedBrand]: true;
  readonly ordinal: string;
}
export interface OperationControlRecovery {
  readonly [recoveryBrand]: true;
}
export type ControlReservationResult =
  | { readonly status: 'reserved'; readonly reservation: OperationControlReservation }
  | { readonly status: 'refused'; readonly reason: 'custody' | 'closed' | 'resource' | 'cancelled' | 'profile';
      readonly reservation?: never };
export type OperationBindingResult =
  | { readonly status: 'bound'; readonly control: BoundOperationControl }
  | { readonly status: 'refused'; readonly reason: 'custody' | 'closed' | 'consumed' | 'cancelled' | 'profile';
      readonly control?: never };
export type SavepointControlResult =
  | { readonly status: 'confirmed'; readonly control: ConfirmedOperationControl }
  | { readonly status: 'refused_before_submission'; readonly control?: never;
      readonly reason: 'custody' | 'closed' | 'consumed' | 'cancelled' | 'profile' }
  | { readonly status: 'confirmed_failure'; readonly control?: never;
      readonly recovery: OperationControlRecovery }
  | { readonly status: 'unavailable'; readonly control?: never;
      readonly recovery: OperationControlRecovery };

export interface OperationControlProducer {
  reserveOperationControl(): ControlReservationResult;
  bindIssuedOperation(reservation: OperationControlReservation,
    issued: IssuedOperationOrdinal): OperationBindingResult;
  submitOperationSavepoint(control: BoundOperationControl): Promise<SavepointControlResult>;
}

export interface ConfirmedOperationAdmission<OriginalAdmissionInput, NativeAdmissionResult> {
  admitConfirmedOperation(control: ConfirmedOperationControl,
    input: OriginalAdmissionInput): Promise<NativeAdmissionResult>;
}
