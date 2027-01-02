import type { Finding } from "../../api";

export type FileDiff = { old_path: string; new_path: string; diff: string; new_file: boolean;
  deleted_file: boolean; renamed_file: boolean };

/** A unified diff per file; new-side lines inside a finding's range are marked with its id. */
export function Diff({ files, findings }: { files: FileDiff[]; findings: Finding[] }) {
  return <>{files.map((f) => {
    const inFile = findings.filter((x) => x.file_path === f.new_path);
    let oldNo = 0, newNo = 0;
    const rows = f.diff.split("\n").filter((l, i, a) => l || i < a.length - 1).map((line, i) => {
      const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)/);
      if (hunk) { oldNo = +hunk[1]; newNo = +hunk[2]; return <tr key={i} className="hunk"><td colSpan={3}>{line}</td></tr>; }
      const kind = line[0] === "+" ? "add" : line[0] === "-" ? "del" : line[0] === "\\" ? "meta" : "ctx";
      const o = kind === "add" || kind === "meta" ? "" : oldNo++;
      const n = kind === "del" || kind === "meta" ? "" : newNo++;
      const hits = n === "" ? [] : inFile.filter((x) => x.line_start <= n && n <= x.line_end);
      return (
        <tr key={i} id={n !== "" ? `L-${f.new_path}-${n}` : undefined} className={`${kind}${hits.length ? " hit" : ""}`}>
          <td className="ln">{o}</td><td className="ln">{n}</td>
          <td className="code">{line}{hits.map((x) => <span key={x.id} className={`badge sev-${x.severity}`}>#{x.id} {x.severity}</span>)}</td>
        </tr>
      );
    });
    const name = f.renamed_file ? `${f.old_path} → ${f.new_path}` : f.new_path;
    return (
      <details key={name} open className="file">
        <summary><code>{name}</code>{f.new_file && " (new)"}{f.deleted_file && " (deleted)"}
          {inFile.length > 0 && <span className="muted"> · {inFile.length} finding(s)</span>}</summary>
        {f.diff ? <table className="diff"><tbody>{rows}</tbody></table>
                : <p className="muted">Diff not shown by GitLab (too large or binary).</p>}
      </details>
    );
  })}</>;
}
