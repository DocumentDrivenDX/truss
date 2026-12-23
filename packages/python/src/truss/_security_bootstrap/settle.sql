-- SPDX-License-Identifier: MIT OR Apache-2.0
UPDATE truss.policy_publication_claim SET settled=true
WHERE NOT settled AND operation_identity_bytes=$1::bytea AND installation_identity_bytes=$2::bytea
 AND policy_profile_bytes=$3::bytea AND generation=$4::bigint
RETURNING pg_catalog.encode(operation_identity_bytes,'hex');
