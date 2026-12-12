// SPDX-License-Identifier: MIT OR Apache-2.0
package main

import (
	"context"
	"strconv"

	"github.com/DocumentDrivenDX/truss/hosts/go"
	"github.com/DocumentDrivenDX/truss/hosts/go/local"
	"github.com/jackc/pgx/v5"
)

func replace(ctx context.Context, s *local.Store, revised bool) error {
	notes := [][2]string{
		{"The ridge trail", "At first light, the path above Juniper Pass follows a seam of pale granite. From the cairn, you can trace the river all the way to the salt marsh."},
		{"Juniper Pass", "Wind has pressed the junipers flat against the saddle. A narrow gap in the trees marks the start of the old survey path."},
		{"Snowmelt channels", "Three channels run down the north face. The smallest disappears under a shelf of stone before it reaches the lake."},
		{"The salt marsh", "The river slows here and spreads through a maze of reeds. At low tide, a mirror of still water catches the outline of the ridge."},
		{"Tidal pools", "A belt of dark rock holds dozens of shallow pools. Look for the tiny trails left in the sand between tides."},
		{"Heron watch", "The best view is from the timber hide beside the inlet. At dusk, herons return in pairs to the far bank."},
	}
	if revised {
		notes[0] = [2]string{"The ridge trail revisited", "A new footbridge crosses the stream below Juniper Pass. The southern approach is open again, with a clear view of the estuary."}
		notes[3][0] = "The salt marsh at dusk"
		notes = append(notes, [2]string{"The new footbridge", "From the middle of the bridge you can see a pair of dippers hunting in the rapids below."})
	}
	projects := []truss.Scope{{Name: "Highlands"}, {Name: "Estuary"}}
	project := func(i int) int { return min(i/3, len(projects)-1) }
	ref := func(i int) truss.Ref {
		return truss.Ref{
			Type: truss.NodeType{DocumentID: "docs", ModuleID: "docs", RecordID: "Document"},
			Key:  []truss.Value{truss.String(projects[project(i)].Name), truss.String(strconv.Itoa(i - 3*project(i) + 1))},
		}
	}
	for i, doc := range notes {
		p := &projects[project(i)]
		p.Nodes = append(p.Nodes, truss.Node{
			Ref:    ref(i),
			Fields: []truss.Field{{Name: "title", Value: truss.String(doc[0])}, {Name: "note", Value: truss.String(doc[1])}},
		})
	}
	for _, pair := range [][2]int{{0, 1}, {0, 3}, {1, 2}, {2, 0}, {3, 4}, {4, 5}, {5, 3}, {5, 0}} {
		a, b := pair[0], pair[1]
		p := &projects[project(a)]
		p.Links = append(p.Links, truss.Link{
			LinkRef: truss.LinkRef{
				Type: truss.LinkType{DocumentID: "docs", ModuleID: "docs", RelationshipID: "links"},
				Key:  truss.String(strconv.Itoa(a) + "-" + strconv.Itoa(b)),
			},
			Source: ref(a), Target: ref(b),
		})
	}
	return s.Write(ctx, func(tx pgx.Tx) error {
		_, err := s.Graph().Replace(ctx, tx, projects, truss.ReplaceOptions{})
		return err
	})
}
