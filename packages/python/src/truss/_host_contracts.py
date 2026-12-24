# SPDX-License-Identifier: MIT OR Apache-2.0
from dataclasses import dataclass
from .execution import HostTransactionPort, TransactionObservation, TransactionHandle

@dataclass
class _Adoption:
    port: HostTransactionPort
    observation: TransactionObservation
    handle: TransactionHandle
    usable: bool = True
    refusal_code: str = "transaction_unusable"
    cancellation: object = None
