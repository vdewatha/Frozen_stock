// node mut.cjs FILE(src/x.ts) OUT test1,test2 [fromLine-toLine]   run in artifacts/api-server
const ts=require(process.cwd()+'/../../node_modules/typescript'),fs=require('fs'),cp=require('child_process');
const [,,file,out,tests,range]=process.argv; const src=fs.readFileSync(file,'utf8'); const sf=ts.createSourceFile(file,src,ts.ScriptTarget.Latest,true);
const [lo,hi]=(range||'0-99999').split('-').map(Number); const K=ts.SyntaxKind; const M=[];
const SW={'<':'<=','<=':'<','>':'>=','>=':'>','===':'!==','!==':'===','&&':'||','||':'&&','+':'-','-':'+','*':'/','/':'*'};
function add(n,a,b,to,why){const l=sf.getLineAndCharacterOfPosition(a).line+1; if(l<lo||l>hi)return; M.push({l,a,b,to,why});}
(function walk(n){
  if(ts.isBinaryExpression(n)){const o=n.operatorToken,t=o.getText(); if(SW[t]&&!((t==='+')&&(ts.isStringLiteralLike(n.left)||ts.isTemplateExpression(n.right)||ts.isTemplateExpression(n.left)))) add(n,o.getStart(),o.end,SW[t],t+' -> '+SW[t]);}
  else if(ts.isPrefixUnaryExpression(n)&&n.operator===K.ExclamationToken) add(n,n.getStart(),n.getStart()+1,'','drop !');
  else if(ts.isNumericLiteral(n)) add(n,n.getStart(),n.end,String(Number(n.text.replace(/_/g,''))===0?1:Number(n.text.replace(/_/g,''))*3),n.text+' changed');
  else if(n.kind===K.TrueKeyword) add(n,n.getStart(),n.end,'false','true -> false');
  else if(n.kind===K.FalseKeyword) add(n,n.getStart(),n.end,'true','false -> true');
  else if(ts.isExpressionStatement(n)&&!/console\./.test(n.getText())) add(n,n.getStart(),n.end,';','drop: '+n.getText().slice(0,60).replace(/\s+/g,' '));
  else if(ts.isReturnStatement(n)&&!n.expression) add(n,n.getStart(),n.end,';','drop return');
  else if(ts.isIfStatement(n)){const e=n.expression; add(n,e.getStart(),e.end,'false','if false: '+e.getText().slice(0,50));}
  else if(ts.isConditionalExpression(n)) add(n,n.getStart(),n.end,`(${n.condition.getText()}) ? (${n.whenFalse.getText()}) : (${n.whenTrue.getText()})`,'swap ?:');
  if(!ts.isImportDeclaration(n)) ts.forEachChild(n,walk);
})(sf);
const done=fs.existsSync(out)?fs.readFileSync(out,'utf8').trim().split('\n').filter(Boolean).length:0;
console.log(M.length,'mistakes, done',done); if(process.env.COUNT)process.exit();
const env={...process.env,PATH:process.cwd()+'/node_modules/.bin:'+process.env.PATH};
try{ const [K0,N0]=(process.env.SHARD||'0/1').split('/').map(Number); const ONLY=JSON.parse(fs.readFileSync('only.json','utf8'))[file]; for(let q=0;q<ONLY.length;q++){ if(q%N0!==K0)continue; const i=ONLY[q]; const m=M[i]; fs.writeFileSync(file,src.slice(0,m.a)+m.to+src.slice(m.b)); const t=Date.now();
  let r=cp.spawnSync('sh',['-c',''+(tests.includes('production-server')?'esbuild src/production-server.ts --bundle --platform=node --packages=external --format=esm --outfile=dist/production-server.js --log-level=error && ':'')+`esbuild ${tests.split(',').map(x=>`src/${x}.test.ts`).join(' ')} --bundle --platform=node --format=esm --outdir=dist/mut --out-extension:.js=.mjs --log-level=error && ${tests.split(',').map(x=>`perl -e "alarm 140; exec @ARGV" node dist/mut/${x}.test.mjs`).join(' && ')}`],{env,encoding:'utf8',timeout:200000,killSignal:'SIGKILL'});
  const why=(r.stdout||'').split('\n').filter(x=>x.startsWith('✖')).slice(0,1).join().slice(0,90);
  fs.appendFileSync(out,JSON.stringify({i,line:m.l,why:m.why,noticed:r.status!==0,by:why||(r.stderr||'').slice(0,80),s:Math.round((Date.now()-t)/1000)})+'\n'); } }
finally{fs.writeFileSync(file,src)} console.log('finished',file);
