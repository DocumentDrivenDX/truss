import type {ProfilePin} from './truss-acceptance-input-v0.1';
export interface ConfigurationCustodyReference {
 readonly interfaceVersion:'truss-configuration-custody-reference/0.1.0';
 readonly installationId:string;readonly sourceEpoch:string;readonly targetIncarnation:string;
 readonly writerXid:string;readonly operationOrdinal:string;
 readonly configurationGeneration:string;
 readonly custodyProfile:ProfilePin;
 readonly capsule:{readonly identity:string;readonly sha256:string;readonly byteLength:string};
}
export type ConfigurationCustodyResolution = {
 readonly outcome:'available';
 readonly capsule:import('./truss-acceptance-input-v0.1').ExactArtifact;
 readonly correspondence:import('./truss-acceptance-input-v0.1').ExactArtifact;
} | {
 readonly outcome:'unavailable';
 readonly reason:'authorization'|'custody'|'profile'|'integrity'|'resource'|'retention';
 readonly capsule?:never;readonly correspondence?:never;
};
