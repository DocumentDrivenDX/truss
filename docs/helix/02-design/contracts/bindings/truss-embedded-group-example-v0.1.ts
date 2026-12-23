import type {Executor,Adoption,Outcome} from './truss-execution-v0.1';
import type {GroupCapability,GroupApplicationResult,GroupRequestSelection} from './truss-group-capability-v0.1';
import type {GroupSemanticInput} from './truss-group-input-v0.1';

export async function applyEmbeddedBatch<HostTransaction>(
  executor:Executor<HostTransaction>, group:GroupCapability,
  adoption:Adoption<HostTransaction>, input:GroupSemanticInput,
  request:GroupRequestSelection,
):Promise<Outcome<GroupApplicationResult>> {
  const adopted=await executor.adoptTransaction(adoption);
  if(adopted.status==='error')return adopted;
  return group.applyInTransaction(adopted.value,input,request);
}

export function pendingCreatedIdentities(result:Outcome<GroupApplicationResult>) {
  if(result.status!=='ok'||result.value.outcome!=='success')return [];
  const response=result.value.response;
  if(response.durability!=='pending')return [];
  return response.semantic.results.flatMap(operation=>
    operation.outcome==='created'?[operation.identity]:[]);
}
