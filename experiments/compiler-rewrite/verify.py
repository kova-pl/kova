from pathlib import Path
import itertools,os,re,subprocess,tempfile
base=Path(__file__).resolve().parent
src=(base/'core.kova').read_text()
assert sorted(re.findall(r'^fn (rewrite_.*) \{$',src,re.M))==sorted((base/'Leaf.signatures').read_text().splitlines())
tests=[]
def val(v): return str(v).lower() if isinstance(v,bool) else str(v)
def record(n,keys,values):
    assert len(keys.split())==len(values)
    return 'Rewrite'+n+' { '+', '.join(k+': '+val(v) for k,v in zip(keys.split(),values))+' }'
def eq(expr,y):tests.append('    assert_eq('+expr+', '+val(y)+')')
def bits(n):return itertools.product((False,True),repeat=n)
for a,b,c,d,e in bits(5):
    arg=record('RouteRequest','needs_emitter prefer_direct strict_direct direct_supported llvm_supported',(a,b,c,d,e))
    expr='rewrite_choose_route('+arg+')'
    res=0 if not a else 2 if d and (b or c) else 3 if c or not e else 1
    eq(expr+'.emitter',res);eq(expr+'.fallback',res==1 and b)
for xs in bits(6):
    arg=record('InputRequest','analysis_only export_kir probe hotpatch legacy_cache pir_complete',xs)
    eq('rewrite_select_input('+arg+')',1 if xs[0] else 2 if any(xs[1:5]) or not xs[5] else 3)
for a,b,c,d in bits(4):
    arg=record('Outcome','cancelled verification_ok emitted published',(a,b,c,d))
    eq('rewrite_commit_reads('+arg+')',not a and b and c and d)
    for n in [0,1]:
        h=record('Handoff','reader_count references_frontend pending_publish_borrows pending_test_metadata_borrows dependencies_detached',(n,a,b,c,d))
        eq('rewrite_finish_frontend('+h+')',not(n or a or b or c) and d)
for a,b,c in bits(3):
    x=record('Snapshot','revision cancelled usable',(1,a,b))
    eq('rewrite_publishable('+x+', '+str(int(c))+')',not a and b and c)
for a,b in itertools.product([-1,0,2],repeat=2):
    eq(f'rewrite_first_impl({a}, {b})',min([x for x in (a,b) if x>=0] or [-1]))
mx=2**63-1
for a,b,c in [(0,0,0),(-1,1,1),(0,-1,5),(2,2,4),(1,mx,mx),(mx,0,mx),(mx,1,mx)]:
    eq(f'rewrite_span_valid({a}, {b}, {c})',a>=0 and b>=0 and a+b<=c)
for m,n,s,k,z in [(10,0,1,0,11),(10,1,1,0,10),(10,1,1,0,9),(10,0,1,1,1),(mx,mx,2,1,1),(0,0,1,0,0),(1,0,1,0,-1)]:
    arg=record('Budget','limit live slots active',(m,n,s,k))
    eq('rewrite_admit('+arg+', '+str(z)+')',-1 if not m or z>m or z<0 else 0 if z+n>m or k==s else 1)
def key(v):return record('CacheKey','schema abi_digest inputs_digest toolchain_digest',v)
v=[1,'"abi"','"src"','"sdk"']
for i in range(6):
    u=v.copy()
    if i<4:u[i]=2 if not i else '"new"'
    eq('rewrite_accept_cache('+key(v)+', '+key(u)+', '+val(i!=4)+')',i==5)
p=record('Position','line column after_cr',(1,1,False))
for byte,line,col in [(65,1,2),(13,2,1),(10,2,1),(10,3,1),(13,4,1),(13,5,1),(200,5,2)]:
    p=f'rewrite_line_position({p}, {byte})'
    eq(p+'.line',line);eq(p+'.column',col)
# Keep test functions small for seed compilers.
names=[]
for i in range(0,len(tests),16):
    name='suite_'+str(i);names.append(name)
    src+='\nfn '+name+'() {\n'+'\n'.join(tests[i:i+16])+'\n}\n'
src+='\nfn main() -> i64 {\n'+''.join('    '+n+'()\n' for n in names)+'    return 0\n}\n'
with tempfile.TemporaryDirectory() as d:
    main=Path(d)/'main.kova';main.write_text(src)
    exe=Path(d)/'verify'
    kova=os.environ.get('KOVA','kova')
    subprocess.run([kova,'check',str(main)],check=True)
    for mode in ([],['--release']):
        subprocess.run([kova,'build',str(main),'-o',str(exe),*mode],check=True)
        subprocess.run([str(exe)],check=True)
        print(mode or 'default',len(tests),'checks passed')
