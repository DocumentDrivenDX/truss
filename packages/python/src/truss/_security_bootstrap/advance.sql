-- SPDX-License-Identifier: MIT OR Apache-2.0
UPDATE truss.policy_generation_guard
SET generation = generation + 1
WHERE singleton = 1
  AND installation_identity_bytes = $1::bytea
  AND policy_profile_bytes = $2::bytea
  AND generation = $3::bigint
  AND generation < 9223372036854775807
  AND NOT EXISTS (SELECT 1 FROM truss.policy_publication_claim WHERE NOT settled)
RETURNING singleton::pg_catalog.text AS singleton,
  pg_catalog.encode(installation_identity_bytes,'hex') AS installation_identity_bytes_hex,
  pg_catalog.encode(policy_profile_bytes,'hex') AS policy_profile_bytes_hex,
  generation::pg_catalog.text AS generation;
