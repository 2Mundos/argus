import { useState } from "react";
import { ActionButton, useAction } from "../ActionButton";
import { downloadInstanceExport, type ImportReport, uploadInstanceImport } from "../api";

const MIN_PASSPHRASE = 12;

function save(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

/** Export this instance to a zip, or import one into an empty instance
 * (docs/specs/instance-export.spec.md). */
export function InstanceExport() {
  const exporting = useAction();
  const importing = useAction();
  const [history, setHistory] = useState(true);
  const [files, setFiles] = useState(false);
  const [withSecrets, setWithSecrets] = useState(true);
  const [passphrase, setPassphrase] = useState("");
  const [exportError, setExportError] = useState<string>();
  const [file, setFile] = useState<File>();
  const [importPassphrase, setImportPassphrase] = useState("");
  const [report, setReport] = useState<ImportReport>();
  const [importError, setImportError] = useState<string>();
  const [done, setDone] = useState(false);

  const passphraseOk = !withSecrets || passphrase.length >= MIN_PASSPHRASE;

  async function exportNow() {
    await exporting.run(async () => {
      setExportError(undefined);
      try {
        const { blob, filename } = await downloadInstanceExport({
          history,
          bytes: history && files,
          secrets: withSecrets ? { mode: "passphrase", passphrase } : { mode: "none" },
        });
        save(blob, filename);
        setPassphrase("");
      } catch (e) {
        setExportError(e instanceof Error ? e.message : String(e));
      }
    }, "export");
  }

  async function check() {
    if (!file) return;
    await importing.run(async () => {
      setImportError(undefined);
      setReport(undefined);
      setDone(false);
      try {
        setReport(await uploadInstanceImport(file, importPassphrase, true));
      } catch (e) {
        setImportError(e instanceof Error ? e.message : String(e));
      }
    }, "check");
  }

  async function confirm() {
    if (!file) return;
    await importing.run(async () => {
      setImportError(undefined);
      try {
        setReport(await uploadInstanceImport(file, importPassphrase, false));
        setDone(true);
        setImportPassphrase("");
      } catch (e) {
        setImportError(e instanceof Error ? e.message : String(e));
      }
    }, "import");
  }

  return (
    <section>
      <h3>Move this instance</h3>
      <p className="muted small">
        Export projects, settings, accounts, integrations, pools, routines, knowledge, tasks and
        history to one zip, and import it into a fresh Argus. The imported instance starts inactive:
        pools at zero replicas, routines off.
      </p>

      <h4>Export</h4>
      <label>
        <input type="checkbox" checked={history} onChange={(e) => setHistory(e.target.checked)} />{" "}
        Include history (tasks, events, conversations)
      </label>
      <label>
        <input
          type="checkbox"
          checked={history && files}
          disabled={!history}
          onChange={(e) => setFiles(e.target.checked)}
        />{" "}
        Include artifact files (can be large)
      </label>
      <label>
        <input
          type="checkbox"
          checked={withSecrets}
          onChange={(e) => setWithSecrets(e.target.checked)}
        />{" "}
        Include secrets, encrypted with a passphrase
      </label>
      {withSecrets ? (
        <label>
          Passphrase (at least {MIN_PASSPHRASE} characters; you need it to import){" "}
          <input
            type="password"
            autoComplete="new-password"
            aria-label="export passphrase"
            value={passphrase}
            onChange={(e) => setPassphrase(e.target.value)}
          />
        </label>
      ) : (
        <p className="muted small">
          Without secrets, accounts import disabled until you add their credentials.
        </p>
      )}
      <div className="toolbar">
        <ActionButton
          type="button"
          disabled={exporting.busy || !passphraseOk}
          pending={exporting.is("export")}
          action={exportNow}
        >
          Export
        </ActionButton>
      </div>
      {exportError && (
        <p className="error" role="alert">
          {exportError}
        </p>
      )}

      <h4>Import</h4>
      <p className="muted small">
        The target must be empty: no tasks, accounts, integrations or projects besides global.
      </p>
      <input
        type="file"
        accept=".zip,application/zip"
        aria-label="export file"
        onChange={(e) => {
          setFile(e.target.files?.[0]);
          setReport(undefined);
          setDone(false);
        }}
      />
      <label>
        Passphrase{" "}
        <input
          type="password"
          autoComplete="off"
          aria-label="import passphrase"
          value={importPassphrase}
          onChange={(e) => setImportPassphrase(e.target.value)}
        />
      </label>
      <div className="toolbar">
        <ActionButton
          type="button"
          disabled={importing.busy || !file}
          pending={importing.is("check")}
          action={check}
        >
          Check file
        </ActionButton>
      </div>
      {importError && (
        <p className="error" role="alert">
          {importError}
        </p>
      )}
      {report && <ImportSummary report={report} />}
      {report?.dry_run && !done && (
        <div className="toolbar">
          <ActionButton
            type="button"
            disabled={importing.busy}
            pending={importing.is("import")}
            action={confirm}
          >
            Import into this instance
          </ActionButton>
        </div>
      )}
    </section>
  );
}

function ImportSummary({ report }: { report: ImportReport }) {
  const rows = Object.values(report.counts).reduce((a, b) => a + b, 0);
  return (
    <div role="status">
      <p>
        {report.dry_run ? "Check passed" : "Imported"}: {rows} rows in{" "}
        {Object.keys(report.counts).length} tables, {report.secret_entries} secret entries.
        {report.restart_required && " Restart Argus to apply the forge integration."}
      </p>
      {report.warnings.length > 0 && (
        <ul>
          {report.warnings.map((w) => (
            <li key={w}>{w}</li>
          ))}
        </ul>
      )}
      {report.activate.length > 0 && (
        <>
          <p>To activate:</p>
          <ul>
            {report.activate.map((a) => (
              <li key={`${a.kind}:${a.id}`}>
                {a.kind} {a.id}: {a.detail}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
