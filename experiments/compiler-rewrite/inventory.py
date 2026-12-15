"""Rebuild a conservative function inventory. This is a lexical audit, not a type checker."""
import csv,re,sys,pathlib,collections
root=pathlib.Path(sys.argv[1])
here=pathlib.Path(__file__).resolve().parent
scope_type=re.compile(r'\b(Input|Decl|Frame|Eval|Emit|Report|Request)Scope\b')
widths=collections.Counter()
rows=[];fields={}
for r in list(csv.reader(open(here/'Field-Owners.tsv'),delimiter='\t'))[1:]:
    fields[r[1]]=r[5]
rename={
'compile_program':'compile_front','compile_program_to_kir':'compile_front + finish_kir',
'compile_input':'capture_inputs + compile_front + handoff','stage1_compile_pir_target':'handoff + build_target',
'stage1_with_pir_codegen':'seal_image + verify_program + handoff','stage1_finish_target':'build_target + plan_artifacts + commit_outputs',
'compile_target_with_backend':'classify_request + select_backend + build_target',
'stage1_verify_pir_source':'verify_program','stage1_emit_native_object':'select_backend + emit_legacy',
'stage1_compile_check':'check_request','stage1_check_target':'check_request',
'lsp_semantic_open':'analyze_request','lsp_semantic_open_with_perf_lint':'analyze_request',
'lsp_semantic_destroy':'snapshot lifetime','lsp_semantic_query':'query_semantic',
'eprintln_token_projection':'lex_projection','lex_source':'lex_file','lex_module_source':'lex_file',
'lookup_trait_impl':'lookup_exact + resolve_impl','st_package_imports':'record_import + lookup_import',
'emit_declaration':'compile_body + commit_body + lower_body','frontend_hir_type_facts':'type_facts',
'move_flow_finish':'solve_moves + plan_cleanup','lower_llvm_emit':'emit_llvm','lookup_function':'lookup_type',
'load_program':'load_closure','validate_body_effects':'check_effects','collect_aggregate_names':'collect_names',
'collect_trait_signatures':'collect_trait_heads + collect_trait_members','fold_comptime_constants':'fold_constants',
'validate_trait_conflicts':'check_conflicts','parse_method_call':'resolve_call + check_receiver + infer_call + record_call'}
rename.pop('lookup_function')
api={r['function']:r['signature'] for r in csv.DictReader(open(here/'Target-API.tsv'),delimiter='\t')}
def strip(s):
    pat=r'//[^\n]*|/\*[\s\S]*?\*/|"(?:\\.|[^"\\\n])*"'
    return re.sub(pat,lambda m:re.sub('[^\n]',' ',m[0]) if m[0]!='"C"' else m[0],s)
start=re.compile(r'(?m)^[ \t]*(?:(?:pub|unsafe|async|extern[ \t]+"C")[ \t]+)*fn[ \t]+(\w+)(?:\[[^\n]+?\])?[ \t]*\(')
for p in sorted((root/'compiler').rglob('*.kova')):
    src=p.read_text();clean=strip(src)
    ms=list(start.finditer(clean))
    for i,m in enumerate(ms):
        stop=ms[i+1].start() if i+1<len(ms) else len(src)
        pos=m.end();depth=1
        while pos<stop and depth:
            depth+=(clean[pos]=='(')-(clean[pos]==')');pos+=1
        assert not depth,(p,src[m.start():m.end()])
        suffix=re.match(r'[ \t]*(?:->[ \t]*[^\n{;]*)?',clean[pos:stop])
        end=pos+suffix.end()
        signature=' '.join(src[m.start():end].split())
        name=m[1];ln=clean.count('\n',0,m.start())+1
        body=clean[end:stop]; path=str(p.relative_to(root))
        ids=sorted(set((a or b).lower() for a,b in re.findall(r'\b(?:ST_([A-Z_0-9]+)|st_(?:set_)?([a-z_0-9]+)\s*\()',body) if (a or b).lower() in fields))
        domains=sorted(set(fields[x] for x in ids))
        scopes=sorted(set(scope_type.findall(signature)))
        widths[len(scopes)]+=1
        target='';intent='review-existing'
        if name in rename:target=rename[name];intent='replace-or-split'
        elif p.name=='state_core.kova' and name.startswith('st_'):intent='retire-state-helper'
        elif name in api and 'CompilerState' in signature:target=name;intent='replace-or-split'
        elif 'CompilerState' in signature or domains or re.search(r'\b(?:CompilerState|st_new|st_slot|st_set_slot)\b',body):intent='redesign-required'
        elif 'FrontendOwners' in signature: intent='owner-lifecycle'
        elif len(scopes)==7: intent='review-all-scopes'
        elif scopes: intent='scoped'
        elif 'ComptimeVM' in signature or 'LspSemantic' in signature or 'CliOptions' in signature: intent='check-indirect-state'
        elif 'extern ' in signature: intent='isolate-ffi'
        rows.append([path,ln,name,signature,intent,target,' | '.join(api[key] for key in target.split(' + ') if key in api),','.join(domains),','.join(scopes)])
with open('Compiler-Inventory.tsv','w') as out:
    w=csv.writer(out,delimiter='\t',lineterminator='\n')
    w.writerow('path line name original_signature action proposed_operation proposed_signature observed_domains scope_parameters'.split());w.writerows(rows)
print(len(rows),len(set(r[0] for r in rows)),sum('CompilerState' in r[3] for r in rows),collections.Counter(r[4] for r in rows))
print('Distinct scope types per signature:',dict(sorted(widths.items())))
