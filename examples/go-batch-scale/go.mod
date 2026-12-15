module example.org/go-batch-scale

go 1.24.0

require (
	github.com/DocumentDrivenDX/truss/hosts/go v0.1.1
	github.com/jackc/pgx/v5 v5.7.6
)

require (
	github.com/DocumentDrivenDX/pgserver/go v0.1.1 // indirect
	github.com/DocumentDrivenDX/weft/bindings/go v0.4.62 // indirect
	github.com/jackc/pgpassfile v1.0.0 // indirect
	github.com/jackc/pgservicefile v0.0.0-20240606120523-5a60cdf6a761 // indirect
	github.com/jackc/puddle/v2 v2.2.2 // indirect
	github.com/klauspost/compress v1.18.2 // indirect
	github.com/tetratelabs/wazero v1.11.0 // indirect
	golang.org/x/crypto v0.37.0 // indirect
	golang.org/x/sync v0.13.0 // indirect
	golang.org/x/sys v0.38.0 // indirect
	golang.org/x/text v0.24.0 // indirect
)

// Measure the library on this branch, including Graph.ApplyBatch, which the
// published v0.1.1 predates.
replace github.com/DocumentDrivenDX/truss/hosts/go => ../../hosts/go
