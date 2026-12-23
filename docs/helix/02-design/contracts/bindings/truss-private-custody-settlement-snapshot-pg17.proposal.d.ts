// CONTRACT-001
export interface PrivateCustodySettlementSnapshotPg17 {
 readonly interfaceVersion:'truss-private-custody-settlement-snapshot-pg17/0.1.0-proposal';
 readonly kind:'original-xid-settlement';
 readonly fields:{
  readonly original_writer_xid:string;
  readonly transaction_status:string|null;
 };
}
