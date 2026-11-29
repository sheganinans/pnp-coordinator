import { createHash } from 'node:crypto';
import { cerebrasEndpoint } from './offline-cerebras-route';

/** Provider-free stream through the same Unix socket and stock native adapter. */
export function calibrationFixture(statement: string, module: string, qualified: boolean) {
  const name = qualified ? module : module.split('.').at(-1);
  const source = `import PEqualNP.Defs

theorem ${name} : ${statement} := by
  intro left right coarse fine
  constructor
  · intro narrow onCoarse i onFine
    exact onCoarse i (narrow i onFine)
  · rintro extend ⟨i, onCoarse, different⟩ onFine
    exact different (onFine i (extend i onCoarse))
`;
  const filename = 'Fixture.lean';
  const sha256 = createHash('sha256').update(source).digest('hex');
  const root = '/run/.workdir/runs/L-calibration-core-08-synthetic';
  let calls = 0;
  let bytes = 0;
  let scope: string | undefined;
  const send = (async (url: RequestInfo | URL, init?: RequestInit) => {
    if (url !== cerebrasEndpoint || typeof init?.body !== 'string') throw new Error('unexpected fixture transport');
    bytes += Buffer.byteLength(init.body);
    const body = JSON.parse(init.body);
    const tools: string[] = body.tools?.map((t: { function: { name: string } }) => t.function.name) ?? [];
    ++calls;
    if (calls === 1) {
      scope = tools.find(t => /^lead_complete_[a-f0-9]{16}$/.test(t));
      if (!scope || !JSON.stringify(body.messages).includes(module)) throw new Error('wrong first native input');
    }
    let tool = 'eval';
    let args: Record<string, string>;
    if (calls === 1) {
      args = { language: 'py', code: `from pathlib import Path\nbrief = Path('${root}/brief.md').read_text()\nassert 'theorem ${module}' in brief\nprint(brief)` };
    } else if (calls <= 8) {
      args = { language: 'py', code: `print(${calls}, 'abcdefghijklmnopqrstuvwxyz ' * 1100)` };
    } else if (calls === 9) {
      args = { language: 'py', code: `Path('${root}/scratch/${filename}').write_bytes(${JSON.stringify(source)}.encode('utf-8'))` };
    } else if (calls === 10 && scope) {
      tool = scope;
      args = { action: 'submit', filename, sha256 };
    } else {
      throw new Error('native Worker forwarded a request after its scoped submit');
    }
    if (!tools.includes(tool)) throw new Error('fixture tool not mounted');
    const chunk = (delta: object, finish_reason: string | null) => `data: ${JSON.stringify({
      id: `fixture-${calls}`, object: 'chat.completion.chunk', model: 'gpt-oss-120b', choices: [{ index: 0, delta, finish_reason }],
    })}\n\n`;
    return new Response(chunk({ role: 'assistant', tool_calls: [{ index: 0, id: `fixture-call-${calls}`, type: 'function',
      function: { name: tool, arguments: JSON.stringify(args) } }] }, null) + chunk({}, 'tool_calls') + 'data: [DONE]\n\n');
  }) as typeof fetch;
  return { send, source, sha256, counts: () => ({ calls, bytes }) };
}
