import {test} from 'node:test';
import assert from 'node:assert/strict';
import {spawnSync} from 'node:child_process';
import {mkdirSync, mkdtempSync, rmSync, writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {diffLatexProjects, expandLatexProject, printed} from '../src/latex-semantic-diff.mjs';

const project = (main, others = {}, extra = {}) => ({mainPath: 'main.tex', ...extra,
  files: Object.entries({'main.tex': main, ...others}).map(([path, text]) => ({path, text}))});
const paper = (preamble, body) => `\\documentclass{article}\n${preamble}\n\\begin{document}\n${body}\n\\end{document}\n`;
const expand = (source, others) => expandLatexProject(project(source, others)).text;
const codes = (source, others) => expandLatexProject(project(source, others)).diagnostics.map((d) => d.code);
const diff = (before, after, options) => diffLatexProjects(project(before), project(after), options);
const changes = (before, after) => diff(before, after).hunks.map((h) => [h.kind, h.before, h.after]);

test('a changed preamble macro is found at every use with its offsets', () => {
  const body = 'AUC was \\result{} here. $x=\\result$ and \\textbf{\\result}, \\result.';
  const v1 = paper('\\newcommand{\\result}{0.23}', body), {hunks, schema} = diff(v1, v1.replace('0.23', '0.25'));
  assert.equal(schema, 'falsify.latex-semantic-diff.v1');
  const uses = [...v1.matchAll(/\\result/g)].map((m) => m.index).slice(1);
  assert.deepEqual(hunks.map((h) => h.useOffset), uses);
  for (const hunk of hunks) {
    const {path, macroName, defOffset, beforeExpanded, afterExpanded, sharedRootGroup} = hunk;
    assert.deepEqual({path, macroName, defOffset, beforeExpanded, afterExpanded}, {path: 'main.tex', macroName: 'result',
      defOffset: v1.indexOf('\\newcommand'), beforeExpanded: '0.23', afterExpanded: '0.25'});
    assert.equal(sharedRootGroup, hunks[0].sharedRootGroup);
  }
});

test('a changed macro is traced through unchanged and changed macros', () => {
  const v1 = '\\newcommand{\\r}{0.23}\\newcommand{\\line}{AUC \\r}\\newcommand{\\w}[1]{(#1)} \\line{} or \\w{\\r}';
  assert.deepEqual(changes(v1, v1.replace('0.23', '0.25')), [['macro', '0.23', '0.25'], ['macro', '0.23', '0.25']]);
  const both = v1.replace('0.23', '0.25').replace('(#1)', '<#1>');
  assert.deepEqual(diff(v1, both).hunks.map((h) => [h.macroName, h.before, h.after]),
    [['r', '0.23', '0.25'], ['w', '(0.23)', '<0.25>'], ['r', '0.23', '0.25']]);
});

test('a macro replaced by its value is no change; an added use is an insertion', () => {
  const def = '\\newcommand{\\r}{0.23} ';
  assert.deepEqual(changes(`${def}is \\r now`, 'is 0.23 now'), []);
  assert.deepEqual(changes(`${def}one \\r two`, `${def.replace('0.23', '0.25')}new \\r one \\r two`),
    [['text', '', 'new 0.25'], ['macro', '0.23', '0.25']]);
});

test('files are read in input order and cycles stop', () => {
  const others = {'sec/a.tex': 'A=\\r \\renewcommand{\\r}{2}', 'b.tex': 'B=\\r'};
  assert.equal(expand('\\newcommand{\\r}{1}\\input{sec/a} M=\\r \\include{b}', others), 'A=1 M=2 B=2');
  assert.equal(expand('\\newcommand{\\r}{1}\\input b \\input{./sec/a.tex}', others), 'B=1 A=1');
  assert.deepEqual(codes('x \\input{a}', {'a.tex': 'y \\input{main}'}), ['INPUT_CYCLE']);
  assert.equal(expand('\\input{a} \\input{a}', {'a.tex': 'y'}), 'y y');
  assert.deepEqual(codes('\\input{gone}'), ['MISSING_INPUT']);
});

test('the main file is the one with a document environment', () => {
  const files = [{path: 'a.tex', text: '% \\begin{document}\nno'}, {path: 'z.tex', text: '\\begin{document}\\input{a}yes\\end{document} after'}];
  assert.equal(expandLatexProject({files}).text, '\\begin{document}noyes\\end{document}');
  assert.throws(() => expandLatexProject({files: [files[1], {...files[1], path: 'y.tex'}]}), /z\.tex, y\.tex/);
  assert.throws(() => expandLatexProject({files, mainPath: 'q.tex'}), /q\.tex/);
});

test('a definition reaches later uses in its own group or environment only', () => {
  assert.equal(expand('\\newcommand{\\r}{1}\\r{} {\\renewcommand{\\r}{2}\\r} \\r'), '1 {2} 1');
  assert.equal(expand('\\newcommand{\\r}{1}\\begin{quote}\\renewcommand\\r{2}\\r\\end{quote} \\r'), '\\begin{quote}2\\end{quote} 1');
  assert.equal(expand('\\newcommand{\\r}{1}\\begingroup\\renewcommand\\r{2}\\r\\endgroup{} \\r'), '\\begingroup2\\endgroup{} 1');
  assert.equal(expand('\\def\\r{1}{\\gdef\\r{2}} \\r'), '{} 2');
  const v1 = '\\newcommand{\\r}{0.23} a \\r{} b \\renewcommand{\\r}{0.30} c \\r';
  assert.deepEqual(changes(v1, v1.replace('0.30', '0.35')), [['macro', '0.30', '0.35']]);
});

test('providecommand keeps a definition from this or an enclosing scope', () => {
  assert.equal(expand('\\newcommand{\\r}{1}\\providecommand{\\r}{2}{\\providecommand{\\r}{3}\\r}\\providecommand{\\s}{4}\\s'), '{1}4');
});

test('arguments, default values and parameter tokens', () => {
  const pct = '\\newcommand{\\pct}[2][12]{#1 of #2\\%}';
  assert.equal(expand(`${pct}\\pct{45} \\pct[7]{45}`), '12 of 45\\% 7 of 45\\%');
  assert.deepEqual(changes(`${pct} \\pct{45}`, `${pct.replace('12', '13')} \\pct{45}`), [['macro', '12 of 45%', '13 of 45%']]);
  assert.equal(expand('\\newcommand*\\x[1]{#1a}\\x{0.2}'), '0.2a');
  assert.equal(expand('\\newcommand{\\half}[1]{<#1>}\\half 25'), '<2>5');
  assert.equal(expand('\\newcommand{\\mk}[2]{\\newcommand{#1}[1]{#2=##1}}\\mk{\\n}{N}\\n{20}'), 'N=20');
  assert.deepEqual(codes('\\newcommand{\\x}[1]{#1} {\\x}'), ['MISSING_ARGUMENT']);
});

test('positional def expands; a delimited def is reported and stays visible', () => {
  assert.equal(expand('\\def\\foo#1#2{#2/#1}\\foo{20}{9}'), '9/20');
  const v1 = '\\newcommand{\\foo}{old}\\def\\foo#1:#2{#1 0.23 #2} \\foo a:b', {text, diagnostics} = expandLatexProject(project(v1));
  assert.deepEqual(diagnostics.map((d) => [d.code, d.macroName]), [['UNSUPPORTED_DEF_PATTERN', 'foo']]);
  assert.match(text, /\\foo a:b$/);
  assert.deepEqual(changes(v1, v1.replace('0.23', '0.25')), [['text', '0.23', '0.25']]);
});

test('nested and higher-order calls expand fully', () => {
  const wrap = '\\newcommand{\\wrap}[1]{(#1)}';
  assert.equal(expand(`${wrap}\\wrap{\\wrap{0.23}}`), '((0.23))');
  assert.equal(expand(`${wrap}\\newcommand{\\apply}[2]{#1{#2}}\\apply{\\wrap}{0.23}`), '(0.23)');
  assert.equal(expand(`${wrap}\\newcommand{\\call}{\\wrap}\\call{0.23}`), '(0.23)');
  const deep = 40, source = `${wrap}${'\\wrap{'.repeat(deep)}x${'}'.repeat(deep)}`;
  assert.deepEqual([expand(source), codes(source)], [`${'('.repeat(deep)}x${')'.repeat(deep)}`, []]);
  const chain = Array.from({length: 30}, (_, i) => `\\def\\${'m'.repeat(i + 1)}{\\${'m'.repeat(i + 2)}}`).join('');
  assert.equal(expand(`${chain}\\def\\${'m'.repeat(31)}{end}\\m`), 'end');
});

test('a real cycle is reported and keeps its token', () => {
  const {text, diagnostics} = expandLatexProject(project('\\def\\a{1\\b}\\def\\b{2\\a} \\a'));
  assert.equal(text, '12\\a');
  assert.deepEqual(diagnostics.map((d) => [d.code, d.macroName]), [['MACRO_CYCLE', 'a']]);
});

test('runaway growth stops with a diagnostic', () => {
  const letters = [...'abcdefghijklmnopqrstuvwxyz'];
  const doubling = letters.map((c, i) => `\\def\\q${c}{${i === 25 ? 'x' : `\\q${letters[i + 1]}`.repeat(2)}}`).join('');
  assert.deepEqual(codes(`${doubling}\\qa`), ['EXPANSION_LIMIT']);
  assert.deepEqual(codes('\\newcommand{\\self}[1]{#1{#1}}\\self{\\self}'), ['EXPANSION_LIMIT']);
  assert.deepEqual(codes('\\newcommand{\\self}[1]{x{#1{#1}}}\\self{\\self}'), ['EXPANSION_LIMIT']);
});

test('renumbering is no change; labels, notes and keys are', () => {
  assert.deepEqual(changes('See Fig.~\\ref{fig:acc} \\cite{a}.', 'See Fig.~\\ref{fig:acc} \\cite{a}.'), []);
  assert.deepEqual(changes('\\hyperref[fig:acc]{Fig. 2} \\bibitem[4]{a}', '\\hyperref[fig:acc]{Fig. 13} \\bibitem[5]{a}'), []);
  assert.deepEqual(changes('\\eqref{eq:a}', '\\eqref{eq:b}'), [['reference', '\\eqref{eq:a}', '\\eqref{eq:b}']]);
  assert.deepEqual(changes('\\citep{a, b}', '\\citep{a,b}'), []);
  assert.deepEqual(changes('\\citep{a,b}', '\\citep{b,a}'), [['citation', '\\citep{a,b}', '\\citep{b,a}']]);
  assert.deepEqual(changes('x \\cite[see][p. 3]{a}.', 'x \\cite[see][p. 4]{a}.'), [['citation', '\\cite[see][p. 3]{a}', '\\cite[see][p. 4]{a}']]);
  assert.deepEqual(changes('\\newcommand{\\f}[1]{Fig.~\\ref{#1}}\\f{a}', '\\newcommand{\\f}[1]{Fig.~\\ref{#1}}\\f{b}'), [['reference', '\\ref{a}', '\\ref{b}']]);
});

test('macros inside citation keys expand before the keys are compared', () => {
  const cite = (value, body = '\\cite{\\key}') => `\\newcommand{\\key}{${value}}${body}`;
  const {hunks, diagnostics} = diff(cite('alpha'), cite('beta'));
  assert.deepEqual([hunks.map((h) => [h.macroName, h.before, h.after]), diagnostics], [[['key', 'alpha', 'beta']], []]);
  assert.deepEqual(changes(cite('alpha'), '\\cite{beta}'), [['citation', '\\cite{alpha}', '\\cite{beta}']]);
  assert.equal(expand(cite('a , b', '\\citep[see, e.g.][p. 3]{ \\key , c}')), '\\citep[see, e.g.][p. 3]{a,b,c}');
  assert.deepEqual(changes(cite('a, b'), cite('a,b')), []);
  assert.deepEqual(changes(cite('a', '\\cite{x, \\key}'), '\\cite{x,a}'), []);
});

test('before and after read as printed and keep their LaTeX', () => {
  const sides = (before, after) => diff(before, after).hunks.map((h) => [h.before, h.beforeLatex, h.after, h.afterLatex]);
  assert.deepEqual(sides('x 40\\% y', 'x 45\\% y'), [['40%', '40\\%', '45%', '45\\%']]);
  assert.deepEqual(sides('x $40\\%$ y', 'x 45 y'), [['40%', '$40\\%$', '45', undefined]]);
  assert.deepEqual(sides('$1{,}234$', '{{1.5}}'), [['1,234', '$1{,}234$', '1.5', '{{1.5}}']]);
  assert.deepEqual(sides('a\\_b\\&c\\#1', '\\$5'), [['a_b&c#1', 'a\\_b\\&c\\#1', '$5', '\\$5']]);
  assert.deepEqual(sides('\\ref{a}', '$x_{10}$'), [['\\ref{a}', undefined, 'x_{10}', '$x_{10}$']]);
  const [macro] = diff('\\newcommand{\\r}{40\\%}\\r', '\\newcommand{\\r}{45\\%}\\r').hunks;
  assert.deepEqual([macro.before, macro.beforeLatex, macro.beforeExpanded], ['40%', '40\\%', '40\\%']);
});

test('inline style is no part of a changed number and no change of its own', () => {
  const raw = String.raw, share = [['text', '40%', '45%']];
  for (const styled of [raw`{\bfseries 40\%}`, raw`{\bf 40\%}`, raw`{\color{red} 40\%}`, raw`{\color[rgb]{1,0,0}\itshape 40\%}`, raw`\textbf{rate 40\%}`,
    raw`\textbf{40\% of X}`, raw`\textcolor{red}{40\%}`, raw`\textcolor[rgb]{1,0,0}{\textbf{\emph{40\%} x}}`, raw`$\mathbf{40\%}$`, raw`\num{40}\%`]) {
    assert.deepEqual(changes(`a ${styled} b`, `a ${styled.replace('40', '45')} b`), share, styled);
  }
  for (const [before, after] of [[raw`\textbf{40\%}`, raw`{\bf 40\%}`], [raw`\textcolor{red}{\emph{a} b}`, 'a b'], [raw`$\mathbf{40}$`, '$40$'],
    [raw`\begin{center}{\bf a}\end{center}`, raw`\begin{center}a\end{center}`], [raw`\textbf{\frac{1}{2}}`, raw`\frac{1}{2}`]]) {
    assert.deepEqual(changes(before, after), [], before);
  }
  const {hunks: [{v1}]} = diff(raw`a {\bfseries 40\%} b`, 'a 45 b');
  assert.deepEqual([v1.start, v1.end], [13, 17]);
});

test('style around arguments and scripts leaves their braces', () => {
  const raw = String.raw;
  for (const command of ['frac{1}', 'sqrt', 'cite', 'ref', 'label', 'footnote']) {
    assert.deepEqual(changes(`\\${command}{40}`, '40').length, 1, command);
    assert.deepEqual(printed(`\\${command}{\\textbf{40}}`), `\\${command}{40}`);
    assert.deepEqual(printed(`\\${command}{\\bf 40}`), `\\${command}{40}`);
  }
  assert.deepEqual(changes(raw`\footnote{\bf 40}`, raw`\footnote{40}`), []);
  assert.deepEqual(changes(raw`$x_{\bf 10}$`, '$x_{10}$'), []);
  assert.deepEqual(changes(raw`$x^\mathrm{10}$`, '$x^{10}$'), []);
  assert.deepEqual(changes(raw`$x^\mathrm{10}$`, '$x^10$'), [['text', 'x^{10}', 'x^10']]);
  assert.equal(expand(raw`\textbf{a} {\bf b}`), raw`\textbf{a} {\bf b}`);
});

test('a changed macro after or inside style keeps its offset and text', () => {
  const v1 = String.raw`\newcommand{\r}{40}\newcommand{\s}{\textbf{\r}} \textbf{a} {\bf b \r} \textcolor{red}{\s} \r`;
  const {hunks} = diff(v1, v1.replace('{40}', '{45}'));
  assert.deepEqual(hunks.map((h) => [h.kind, h.macroName, h.before, h.after]), Array(3).fill(['macro', 'r', '40', '45']));
  assert.deepEqual(hunks.map((h) => h.useOffset), [v1.indexOf('b \\r') + 2, v1.lastIndexOf('\\s'), v1.lastIndexOf('\\r')]);
  const styled = String.raw`\newcommand{\s}[1]{\textbf{#1}} \s{40}`;
  assert.deepEqual(changes(styled, styled.replace('textbf', 'emph')), []);
});

test('money keeps its spaces in a diff, but not in the expanded text; a formula is never money', () => {
  assert.deepEqual(changes('cost $40 to $50 now', 'cost $45 to $50 now'), [['text', '$40', '$45']]);
  assert.deepEqual(changes('cost $40 to $50 now', 'cost $40 to $55 now'), [['text', '$50', '$55']]);
  assert.deepEqual(changes('$1,000 and $2,000', '$1,500 and $2,000'), [['text', '$1,000', '$1,500']]);
  assert.deepEqual(changes('$40 - $50', '$45 - $50'), [['text', '$40', '$45']]);
  assert.deepEqual(changes('\\$40 to \\$50', '\\$45 to \\$50'), [['text', '$40', '$45']]);
  assert.equal(expand('$40 to $50'), '$40to$50');
  for (const formula of ['$x = 1$2', '\\(x = 1\\)2', '\\(40 to \\)50', '$40 + $50', '$40 to \\alpha $50', '$40 to $x']) {
    assert.equal(changes(formula, 'gone')[0][1], printed(expand(formula)), formula);
  }
});

test('printed drops style, paired math and escapes only', () => {
  const raw = String.raw;
  for (const [latex, text] of [[raw`{\bfseries 40\%}`, '40%'], [raw`$\mathbf{40\%}$`, '40%'], ['$40 to $50', '$40 to $50'], [raw`\$40 to \$50`, '$40 to $50'],
    [raw`\item\textbf{A}\emph{b}`, raw`\item Ab`], [raw`{\bf a {\it b}}`, 'a b'], [raw`\\\textbf{4}`, raw`\\4`], [raw`\{\bf 4\}`, raw`\{\bf 4\}`]]) {
    assert.equal(printed(latex), text);
  }
});

test('a passage too different to line up is reported as coarse', () => {
  const twice = (letter) => Array.from({length: 2600}, (_, i) => `${letter}${i % 1300}`).join(' ');
  const {hunks, diagnostics} = diff(`same ${twice('a')}`, `same ${twice('b')}`);
  assert.equal(hunks.length, 1);
  assert.deepEqual(diagnostics, [{code: 'COARSE_ALIGNMENT_FALLBACK', path: 'main.tex', offset: 5, beforeWords: 2600, afterWords: 2600, maxEdits: 5000}]);
});

test('spacing and comments are no change', () => {
  assert.deepEqual(changes('a  b % note\nc $x = 1$', 'a b\nc $x=1$ % other'), []);
  assert.deepEqual(changes('a 0.23, b', 'a 0.25, b'), [['text', '0.23,', '0.25,']]);
});

test('missing figures and tables', () => {
  const float = (env, n) => `\\begin{${env}}[t]\\includegraphics[width=1cm]{${env}/${n}.pdf}\\caption{C${n}}\\label{${env}:${n}}\\end{${env}}\n`;
  const v1 = [1, 2, 3].map((n) => float('figure', n)).join('') + float('table*', 1), missing = (after) => diff(v1, after).diagnostics;
  assert.deepEqual(missing(v1), []);
  assert.deepEqual(missing(v1.replace(float('figure', 3), '')), [{code: 'MISSING_FIGURE', path: 'main.tex',
    offset: v1.indexOf(float('figure', 3)), labels: ['figure:3'], assets: ['figure/3']}]);
  assert.deepEqual(missing(v1.replace(float('table*', 1), '')).map((d) => [d.code, d.labels]), [['MISSING_TABLE', ['table*:1']]]);
  assert.deepEqual(missing(v1.replace('\\includegraphics[width=1cm]{figure/2.pdf}', '')).map((d) => [d.code, d.labels, d.assets]), [['MISSING_FIGURE', [], ['figure/2']]]);
  const bare = (n) => `\\begin{table}\\begin{tabular}{c}${n}\\end{tabular}\\end{table}`;
  assert.deepEqual(diff(bare(1) + bare(2), bare(2)).diagnostics.map((d) => [d.code, d.offset]), [['MISSING_TABLE', 0]]);
});

test('a SyncTeX box needs the same known build as its version', () => {
  const run = (boxHash, versionHash) => diffLatexProjects(project('x\n0.23', {}, {buildHash: versionHash}), project('x\n0.25', {}, {buildHash: 'B2'}),
    {boxes: [{version: 'v1', buildHash: boxHash, path: 'main.tex', line: 2, pageIndex: 0}]});
  const good = run('B1', 'B1');
  assert.deepEqual([good.diagnostics, good.hunks[0].v1.boxes.length, good.hunks[0].v2.boxes], [[], 1, undefined]);
  for (const [boxHash, versionHash] of [['B1', 'B2'], [undefined, undefined], ['', ''], ['B1', undefined], [undefined, 'B1']]) {
    const {diagnostics, hunks} = run(boxHash, versionHash);
    assert.deepEqual([diagnostics.map((d) => d.code), hunks[0].v1.boxes], [['SYNCTEX_BUILD_MISMATCH'], undefined]);
  }
});

test('a rewritten paper aligns by its shared words', () => {
  const words = Array.from({length: 6000}, (_, i) => `w${i % 700} t${i}`), v1 = words.join(' ');
  const v2 = words.map((w, i) => (i % 50 ? w : `n${i}`)).join(' ');
  assert.equal(diff(v1, v2).hunks.length, 120);
  // No word is unique here, yet every use of the macro still lines up.
  const repeated = Array.from({length: 20000}, (_, i) => `w${i % 300}${i % 10 ? '' : ' \\r'}`).join(' ');
  const {hunks} = diff(`\\newcommand{\\r}{1} ${repeated}`, `\\newcommand{\\r}{2} ${repeated.replaceAll('w77 ', 'q ')}`);
  assert.deepEqual([hunks.filter((h) => h.kind === 'macro').length, hunks.filter((h) => h.kind === 'text').length], [2000, 67]);
});

test('alignment agrees with a direct longest common subsequence', () => {
  let seed = 7;
  const next = (n) => (seed = (seed * 16807) % 2147483647) % n;
  const lcs = (a, b) => {
    const row = new Array(b.length + 1).fill(0);
    for (const x of a) for (let j = 1, corner = 0; j <= b.length; j++) [corner, row[j]] = [row[j], x === b[j - 1] ? corner + 1 : Math.max(row[j], row[j - 1])];
    return row.at(-1);
  };
  for (let round = 0; round < 300; round++) {
    const [a, b] = [0, 1].map(() => Array.from({length: 2 + next(14)}, () => 'ab'[next(2)].repeat(2)));
    const {hunks} = diff(a.join(' '), b.join(' ')), size = (text) => text.split(' ').filter(Boolean).length;
    const kept = a.length - hunks.reduce((sum, h) => sum + size(h.before), 0);
    assert.equal(kept, b.length - hunks.reduce((sum, h) => sum + size(h.after), 0));
    assert.ok(kept <= lcs(a, b) && kept >= lcs(a, b) - 1, `${a} | ${b}: ${kept} of ${lcs(a, b)}`);
  }
});

test('command line compares directories and a named main file', () => {
  const root = mkdtempSync(join(tmpdir(), 'latex-diff-'));
  try {
    for (const [version, value] of [['v1', '0.23'], ['v2', '0.25']]) {
      mkdirSync(join(root, version, 'sec'), {recursive: true});
      writeFileSync(join(root, version, 'main.tex'), paper(`\\newcommand{\\r}{${value}}`, '\\input{sec/a}'));
      writeFileSync(join(root, version, 'sec', 'a.tex'), Buffer.from('caf\u00e9 \\r', 'latin1'));
    }
    const run = (...args) => spawnSync(process.execPath, [fileURLToPath(new URL('../src/latex-semantic-diff.mjs', import.meta.url)), ...args], {encoding: 'utf8'});
    const {stdout, status} = run('--v1', join(root, 'v1'), '--v2', join(root, 'v2', 'main.tex')), [hunk, ...rest] = JSON.parse(stdout).hunks;
    assert.deepEqual([status, hunk.path, hunk.useOffset, hunk.before, hunk.after, rest], [0, 'sec/a.tex', 5, '0.23', '0.25', []]);
    assert.equal(run('--v1', root).status, 1);
  } finally {
    rmSync(root, {recursive: true});
  }
});
