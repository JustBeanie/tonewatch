import { useEffect, useState } from "react";
import { request } from "../../api/client";
import { errorText, formatBytes } from "../admin/shared";

const MASK = "[REDACTED]";
type Stored = Record<string, unknown> & {
    id: string;
    name: string;
    type: string;
    enabled: boolean;
    retention: string;
};
type Field = {
    key: string;
    label: string;
    kind?: "secret" | "check" | "textarea";
    show?: (form: Form) => boolean;
};
type Form = Record<string, string | boolean>;
type Preview = { calls: number; bytes: number; existing: number; filtered: number };

const serviceAccount = (form: Form) => form.auth !== "refresh_token";
const refreshToken = (form: Form) => form.auth === "refresh_token";
const FIELDS: Record<string, Field[]> = {
    s3: [
        { key: "bucket", label: "Bucket" },
        { key: "region", label: "Region" },
        { key: "endpoint_url", label: "Endpoint URL (MinIO, R2, B2)" },
        { key: "path_style", label: "Path-style addressing", kind: "check" },
        { key: "access_key_id", label: "Access key ID" },
        { key: "secret_access_key", label: "Secret access key", kind: "secret" },
        { key: "allow_private_endpoint", label: "Allow a private-range endpoint", kind: "check" },
        { key: "allow_insecure_http", label: "Allow plain http", kind: "check" },
    ],
    webdav: [
        { key: "url", label: "WebDAV URL" },
        { key: "username", label: "Username" },
        { key: "app_password", label: "App password", kind: "secret" },
        { key: "base_path", label: "Base folder" },
        { key: "allow_private_endpoint", label: "Allow a private-range endpoint", kind: "check" },
        { key: "allow_insecure_http", label: "Allow plain http", kind: "check" },
    ],
    gdrive: [
        {
            key: "service_account_json",
            label: "Service account key (JSON)",
            kind: "secret",
            show: serviceAccount,
        },
        { key: "shared_drive_id", label: "Shared Drive ID", show: serviceAccount },
        { key: "client_id", label: "OAuth client ID", show: refreshToken },
        { key: "client_secret", label: "OAuth client secret", kind: "secret", show: refreshToken },
        { key: "refresh_token", label: "Refresh token", kind: "secret", show: refreshToken },
        { key: "parent_folder_id", label: "Parent folder ID" },
        { key: "folder", label: "Folder" },
    ],
};
const BLANK: Form = { type: "s3", name: "", retention: "copy", auth: "service_account" };

function formFrom(item: Stored): Form {
    const form: Form = { ...BLANK };
    for (const [key, value] of Object.entries(item)) {
        if (typeof value === "boolean") form[key] = value;
        else if (typeof value === "string") form[key] = value === MASK ? "" : value;
    }
    return form;
}

function bodyFrom(form: Form, original: Stored | undefined): Record<string, unknown> {
    const body: Record<string, unknown> = original
        ? { ...original }
        : { id: crypto.randomUUID(), enabled: true };
    body.type = form.type;
    body.name = form.name;
    body.retention = form.retention;
    if (form.type === "gdrive") body.auth = form.auth;
    for (const field of FIELDS[String(form.type)] ?? []) {
        const value = form[field.key];
        if (field.kind === "check") body[field.key] = Boolean(value);
        else if (field.kind === "secret" && !value)
            // An empty secret keeps the stored one through the masked placeholder.
            body[field.key] = original?.[field.key] === MASK ? MASK : undefined;
        else body[field.key] = value || undefined;
    }
    return body;
}

export function ArchiveTargets() {
    const [items, setItems] = useState<Stored[]>([]);
    const [form, setForm] = useState<Form>(BLANK);
    const [editing, setEditing] = useState<Stored>();
    const [message, setMessage] = useState("");
    const [results, setResults] = useState<Record<string, string>>({});
    const [range, setRange] = useState({ target: "", since: "", until: "" });
    const [preview, setPreview] = useState<Preview>();
    const load = () =>
        request<Stored[]>("archive-targets")
            .then(setItems)
            .catch((reason: unknown) => setMessage(errorText(reason)));
    useEffect(() => {
        void load();
    }, []);
    const set = (key: string, value: string | boolean) =>
        setForm((current) => ({ ...current, [key]: value }));
    async function save(event: React.FormEvent<HTMLFormElement>) {
        event.preventDefault();
        setMessage("");
        const body = bodyFrom(form, editing);
        try {
            await request(editing ? `archive-targets/${editing.id}` : "archive-targets", {
                method: editing ? "PUT" : "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
            });
            setMessage(editing ? "Target updated" : "Target saved");
            setEditing(undefined);
            setForm(BLANK);
            await load();
        } catch (reason) {
            setMessage(errorText(reason));
        }
    }
    async function toggle(item: Stored) {
        try {
            await request(`archive-targets/${item.id}`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ...item, enabled: !item.enabled }),
            });
            await load();
        } catch (reason) {
            setMessage(errorText(reason));
        }
    }
    async function remove(item: Stored) {
        if (!window.confirm(`Delete archive target ${item.name}? Queued jobs are cancelled.`))
            return;
        try {
            await request(`archive-targets/${item.id}`, { method: "DELETE" });
            await load();
        } catch (reason) {
            setMessage(errorText(reason));
        }
    }
    async function test(item: Stored) {
        setResults((current) => ({ ...current, [item.id]: "Testing…" }));
        try {
            const result = await request<{ ok: boolean; error?: string | null }>(
                `archive-targets/${item.id}/test`,
                { method: "POST" },
            );
            setResults((current) => ({
                ...current,
                [item.id]: result.ok ? "Connection works" : result.error || "Test failed",
            }));
        } catch (reason) {
            setResults((current) => ({ ...current, [item.id]: errorText(reason) }));
        }
    }
    async function backfill(apply: boolean) {
        setMessage("");
        try {
            const result = await request<Preview & { queued: number }>(
                `archive-targets/${range.target}/backfill${apply ? "" : "/preview"}`,
                {
                    method: "POST",
                    headers: { "Content-Type": "application/json" },
                    body: JSON.stringify({
                        // Whole local days: from the first day's start to the last day's end.
                        since: new Date(`${range.since}T00:00:00`).toISOString(),
                        until: new Date(`${range.until}T23:59:59.999`).toISOString(),
                    }),
                },
            );
            if (apply) {
                setPreview(undefined);
                setMessage(`Queued ${result.queued} calls`);
            } else setPreview(result);
        } catch (reason) {
            setMessage(errorText(reason));
        }
    }
    const fields = (FIELDS[String(form.type)] ?? []).filter(
        (field) => !field.show || field.show(form),
    );
    return (
        <>
            <h1>Archive targets</h1>
            {message && <p role="status">{message}</p>}
            {items.map((item) => (
                <div className="card" key={item.id} data-testid={`archive-target-${item.id}`}>
                    <b>{item.name}</b> · {item.type} · {item.retention} ·{" "}
                    {item.enabled ? "enabled" : "disabled"}
                    <span>. Credentials are write-only.</span>
                    <div>
                        <button type="button" onClick={() => void test(item)}>
                            Test connection
                        </button>
                        <button
                            type="button"
                            onClick={() => {
                                setEditing(item);
                                setForm(formFrom(item));
                            }}
                        >
                            Edit
                        </button>
                        <button type="button" onClick={() => void toggle(item)}>
                            {item.enabled ? "Disable" : "Enable"}
                        </button>
                        <button
                            type="button"
                            className="secondary"
                            onClick={() => void remove(item)}
                        >
                            Delete
                        </button>
                    </div>
                    {results[item.id] && <p role="status">{results[item.id]}</p>}
                </div>
            ))}
            <form className="form" onSubmit={save} aria-label="Archive target">
                <h2>{editing ? `Edit ${editing.name}` : "Add a target"}</h2>
                <label htmlFor="archive-name">
                    Name
                    <input
                        id="archive-name"
                        value={String(form.name)}
                        onChange={(event) => set("name", event.target.value)}
                        required
                    />
                </label>
                <label htmlFor="archive-type">
                    Type
                    <select
                        id="archive-type"
                        value={String(form.type)}
                        disabled={Boolean(editing)}
                        onChange={(event) => set("type", event.target.value)}
                    >
                        <option value="s3">S3-compatible</option>
                        <option value="webdav">WebDAV</option>
                        <option value="gdrive">Google Drive</option>
                    </select>
                </label>
                {form.type === "gdrive" && (
                    <label htmlFor="archive-auth">
                        Google auth
                        <select
                            id="archive-auth"
                            value={String(form.auth)}
                            onChange={(event) => set("auth", event.target.value)}
                        >
                            <option value="service_account">Service account (Shared Drive)</option>
                            <option value="refresh_token">OAuth refresh token</option>
                        </select>
                    </label>
                )}
                <label htmlFor="archive-retention">
                    Retention
                    <select
                        id="archive-retention"
                        value={String(form.retention)}
                        onChange={(event) => set("retention", event.target.value)}
                    >
                        <option value="copy">Copy (keep local files)</option>
                        <option value="offload">Offload (delete local files after upload)</option>
                    </select>
                </label>
                {fields.map((field) => {
                    const id = `archive-${field.key}`;
                    const value = form[field.key];
                    if (field.kind === "check")
                        return (
                            <label key={field.key} htmlFor={id}>
                                <input
                                    id={id}
                                    type="checkbox"
                                    checked={Boolean(value)}
                                    onChange={(event) => set(field.key, event.target.checked)}
                                />
                                {field.label}
                            </label>
                        );
                    const secret = field.kind === "secret";
                    const stored = secret && editing?.[field.key] === MASK;
                    const common = {
                        id,
                        value: typeof value === "string" ? value : "",
                        placeholder: stored ? "Stored (leave blank to keep)" : undefined,
                        onChange: (
                            event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>,
                        ) => set(field.key, event.target.value),
                    };
                    return (
                        <label key={field.key} htmlFor={id}>
                            {field.label}
                            {secret ? " (write-only)" : ""}
                            {field.key === "service_account_json" ? (
                                <textarea {...common} rows={4} />
                            ) : (
                                <input
                                    {...common}
                                    type={secret ? "password" : "text"}
                                    autoComplete={secret ? "new-password" : "off"}
                                />
                            )}
                        </label>
                    );
                })}
                <button>{editing ? "Save changes" : "Save target"}</button>
                {editing && (
                    <button
                        type="button"
                        className="secondary"
                        onClick={() => {
                            setEditing(undefined);
                            setForm(BLANK);
                        }}
                    >
                        Cancel
                    </button>
                )}
            </form>
            <section className="card" aria-label="Backfill">
                <h2>Backfill</h2>
                <p>
                    Queue existing calls in a date range. Preview first; calls already queued for
                    the target are skipped.
                </p>
                <label htmlFor="backfill-target">
                    Target
                    <select
                        id="backfill-target"
                        value={range.target}
                        onChange={(event) => {
                            setRange({ ...range, target: event.target.value });
                            setPreview(undefined);
                        }}
                    >
                        <option value="">Choose a target</option>
                        {items.map((item) => (
                            <option key={item.id} value={item.id}>
                                {item.name}
                            </option>
                        ))}
                    </select>
                </label>
                <label htmlFor="backfill-since">
                    From
                    <input
                        id="backfill-since"
                        type="date"
                        value={range.since}
                        onChange={(event) => setRange({ ...range, since: event.target.value })}
                    />
                </label>
                <label htmlFor="backfill-until">
                    To
                    <input
                        id="backfill-until"
                        type="date"
                        value={range.until}
                        onChange={(event) => setRange({ ...range, until: event.target.value })}
                    />
                </label>
                <button
                    type="button"
                    disabled={!range.target || !range.since || !range.until}
                    onClick={() => void backfill(false)}
                >
                    Preview
                </button>
                {preview && (
                    <>
                        <p role="status">
                            {preview.calls} calls, {formatBytes(preview.bytes)} to upload (
                            {preview.existing} already queued, {preview.filtered} filtered out)
                        </p>
                        <button
                            type="button"
                            disabled={preview.calls === 0}
                            onClick={() => void backfill(true)}
                        >
                            Queue {preview.calls} calls
                        </button>
                    </>
                )}
            </section>
        </>
    );
}
