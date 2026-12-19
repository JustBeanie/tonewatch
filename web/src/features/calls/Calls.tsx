import { useEffect, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { request } from "../../api/client";
import { useWsEvents } from "../../lib/ws";
import { IncidentCard, Incident, useCallIncidents } from "../cad/Incidents";
type Call = {
    id: string;
    started_at: string;
    source_id: string;
    status: string;
    has_cad?: boolean;
    has_transcript?: boolean;
};
type Transcript = {
    text: string;
    engine: string;
    model?: string | null;
    language?: string | null;
    created_at?: string | null;
};
type Agency = { id: string; name: string };
type Detail = Call & {
    tone_sets: {
        toneset_id: string;
        detected_at: string;
        agency?: { id: string; name: string; kind: string } | null;
    }[];
    recordings: {
        id: number;
        format: string;
        url: string;
        archived_target_id?: string | null;
    }[];
    archive?: ArchiveStatus[];
    alert_attempts: Record<string, unknown>[];
    cad_incidents: Incident[];
    transcript?: Transcript | null;
};
type ArchiveStatus = {
    target_id: string;
    target_name: string | null;
    status: string;
    completed_at: string | null;
};
const ARCHIVE_LABEL: Record<string, string> = {
    done: "archived",
    pending: "queued",
    running: "uploading",
    failed: "failed",
    skipped: "skipped by filters",
    cancelled: "cancelled",
};
export function Calls() {
    const [p, setP] = useSearchParams();
    const [items, setItems] = useState<Call[]>([]);
    const [agencies, setAgencies] = useState<Agency[]>([]);
    useEffect(() => {
        request<Agency[]>("agencies")
            .then((value) => {
                if (Array.isArray(value)) setAgencies(value);
            })
            .catch(() => undefined);
    }, []);
    useEffect(() => {
        const q = new URLSearchParams(p);
        q.set("limit", "50");
        request<{ items: Call[] }>(`calls?${q}`)
            .then((v) => setItems(v.items))
            .catch(() => undefined);
    }, [p]);
    useWsEvents("events", (message) => {
        const key =
            message.type === "call_enriched"
                ? "has_cad"
                : message.type === "call_transcribed"
                  ? "has_transcript"
                  : undefined;
        if (!key) return;
        const callId = String(message.data?.call_id ?? "");
        setItems((old) =>
            old.map((item) => (item.id === callId ? { ...item, [key]: true } : item)),
        );
    });
    return (
        <>
            <h1>Calls</h1>
            <form
                className="card"
                onSubmit={(e) => {
                    e.preventDefault();
                    const f = new FormData(e.currentTarget);
                    setP((o) => {
                        const n = new URLSearchParams(o);
                        ["source", "toneset", "agency_id", "since", "until", "q"].forEach((k) => {
                            const v = String(f.get(k) || "");
                            v ? n.set(k, v) : n.delete(k);
                        });
                        return n;
                    });
                }}
            >
                <label htmlFor="source">
                    Source
                    <input id="source" name="source" defaultValue={p.get("source") ?? ""} />
                </label>
                <label htmlFor="agency_id">
                    Agency
                    <select id="agency_id" name="agency_id" defaultValue={p.get("agency_id") ?? ""}>
                        <option value="">All agencies</option>
                        {agencies.map((agency) => (
                            <option key={agency.id} value={agency.id}>
                                {agency.name}
                            </option>
                        ))}
                    </select>
                </label>
                <label htmlFor="toneset">
                    Tone set
                    <input id="toneset" name="toneset" defaultValue={p.get("toneset") ?? ""} />
                </label>
                <label htmlFor="q">
                    Transcript contains
                    <input id="q" name="q" type="search" defaultValue={p.get("q") ?? ""} />
                </label>
                <label htmlFor="since">
                    From
                    <input id="since" name="since" type="date" />
                </label>
                <label htmlFor="until">
                    To
                    <input id="until" name="until" type="date" />
                </label>
                <button>Filter</button>
            </form>
            {items.length ? (
                items.map((c) => (
                    <p key={c.id}>
                        <Link to={`/calls/${c.id}`}>
                            {c.started_at} · {c.source_id} · {c.status}
                        </Link>
                        {c.has_cad ? <span aria-label="CAD incident"> CAD</span> : null}
                        {c.has_transcript ? <span aria-label="Transcript"> Transcript</span> : null}
                    </p>
                ))
            ) : (
                <p>No calls found.</p>
            )}
        </>
    );
}
export function CallDetail() {
    const { id } = useParams();
    const [d, setD] = useState<Detail>();
    const [fmt, setFmt] = useState("");
    useEffect(() => {
        if (id)
            request<Detail>(`calls/${id}`)
                .then(setD)
                .catch(() => undefined);
    }, [id]);
    const incidents = useCallIncidents(id, d?.cad_incidents ?? []);
    useWsEvents("events", (message) => {
        if (message.type === "call_archived" && String(message.data?.call_id) === id) {
            const data = message.data ?? {};
            const update: ArchiveStatus = {
                target_id: String(data.target_id ?? ""),
                target_name: (data.target_name as string | null | undefined) ?? null,
                status: "done",
                completed_at: (data.archived_at as string | null | undefined) ?? null,
            };
            setD((old) =>
                old
                    ? {
                          ...old,
                          archive: [
                              ...(old.archive ?? []).filter(
                                  (item) => item.target_id !== update.target_id,
                              ),
                              update,
                          ],
                      }
                    : old,
            );
            return;
        }
        if (message.type !== "call_transcribed" || String(message.data?.call_id) !== id) return;
        const data = message.data ?? {};
        setD((old) =>
            old
                ? {
                      ...old,
                      transcript: {
                          text: String(data.text ?? ""),
                          engine: String(data.engine ?? ""),
                          model: (data.model as string | null | undefined) ?? null,
                          language: (data.language as string | null | undefined) ?? null,
                          created_at: (data.created_at as string | null | undefined) ?? null,
                      },
                  }
                : old,
        );
    });
    if (!d) return <p>Loading call…</p>;
    const r = d.recordings.find((x) => x.format === fmt) || d.recordings[0];
    return (
        <>
            <h1>Call {d.id}</h1>
            <p>
                {d.started_at} · {d.source_id}
            </p>
            {incidents.length ? (
                <section aria-label="CAD incidents">
                    <h2>CAD incidents</h2>
                    {incidents.map((incident) => (
                        <IncidentCard
                            key={`${incident.feed_id}-${incident.incident_id}`}
                            incident={incident}
                            callStart={d.started_at}
                        />
                    ))}
                </section>
            ) : null}
            {d.transcript ? (
                <section aria-label="Transcript">
                    <h2>Transcript</h2>
                    <blockquote>{d.transcript.text}</blockquote>
                    <p>
                        Machine transcript by {d.transcript.engine}
                        {d.transcript.model ? ` (${d.transcript.model})` : ""}
                        {d.transcript.language ? ` · ${d.transcript.language}` : ""}. It may contain
                        errors; check the recording.
                    </p>
                </section>
            ) : null}
            <h2>Matched tone sets</h2>
            <ul>
                {d.tone_sets.map((t) => (
                    <li key={t.toneset_id}>
                        {t.toneset_id} at {t.detected_at}
                        {t.agency ? ` · ${t.agency.name} (${t.agency.kind})` : ""}
                    </li>
                ))}
            </ul>
            {d.recordings.length > 1 && (
                <label htmlFor="format">
                    Format
                    <select
                        id="format"
                        value={fmt || d.recordings[0]?.format || ""}
                        onChange={(e) => setFmt(e.target.value)}
                    >
                        {d.recordings.map((x) => (
                            <option key={x.format}>{x.format}</option>
                        ))}
                    </select>
                </label>
            )}
            {r?.archived_target_id && (
                <p>
                    Archived to{" "}
                    {d.archive?.find((item) => item.target_id === r.archived_target_id)
                        ?.target_name ?? r.archived_target_id}
                    ; the local copy was removed and playback streams from the archive.
                </p>
            )}
            {r && (
                <>
                    <audio controls src={r.url} />
                    <a href={r.url} download>
                        Download recording
                    </a>
                </>
            )}
            {d.archive?.length ? (
                <section aria-label="Archive">
                    <h2>Archive</h2>
                    <ul>
                        {d.archive.map((item) => (
                            <li key={item.target_id}>
                                {item.target_name ?? item.target_id}:{" "}
                                {ARCHIVE_LABEL[item.status] ?? item.status}
                                {item.completed_at && item.status === "done"
                                    ? ` at ${item.completed_at}`
                                    : ""}
                            </li>
                        ))}
                    </ul>
                </section>
            ) : null}
            <h2>Alert attempts</h2>
            {d.alert_attempts.length ? (
                <table>
                    <tbody>
                        {d.alert_attempts.map((a, i) => (
                            <tr key={i}>
                                <td>{String(a.status ?? "attempt")}</td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            ) : (
                <p>No alert attempts.</p>
            )}
        </>
    );
}
