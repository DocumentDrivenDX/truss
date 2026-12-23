INSERT INTO truss.policy_publication_claim
 (operation_identity_bytes, installation_identity_bytes, policy_profile_bytes, generation)
SELECT $1::bytea, installation_identity_bytes, policy_profile_bytes, generation
FROM truss.policy_generation_guard
WHERE singleton=1 AND installation_identity_bytes=$2::bytea
 AND policy_profile_bytes=$3::bytea AND generation=$4::bigint
RETURNING pg_catalog.encode(operation_identity_bytes,'hex');
