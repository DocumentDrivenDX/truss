import type {ProfilePin} from './truss-acceptance-input-v0.1';
import type {CatalogView as LegacyView, CatalogDefinitionEntry as LegacyEntry} from './truss-catalog-view-v0.1';
export interface CatalogDefinitionEntry extends Omit<LegacyEntry,'definition'|'dependencies'|'provenance'> {
  readonly definition: {readonly sha256: string};
  readonly dependencies: readonly string[];
  readonly provenance: Omit<Extract<LegacyEntry['provenance'],{kind:'accepted_document'}>,'extractionProfile'>;
}
export interface CatalogView extends Omit<LegacyView,'interfaceVersion'|'definitions'> {
  readonly interfaceVersion: 'truss-catalog-view/0.2.0';
  readonly extractionProfile: ProfilePin;
  readonly definitions: readonly CatalogDefinitionEntry[];
}
