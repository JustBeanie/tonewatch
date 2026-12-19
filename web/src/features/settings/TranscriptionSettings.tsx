import { useEffect, useState } from "react";
import { request } from "../../api/client";

const REDACTED = "[REDACTED]";

type Transcription = {
    enabled: boolean;
    engine: "wyoming" | "openai";
    wyoming: { host: string; port: number; model?: string | null };
    openai: { base_url: string; model: string; api_key: string };
    language?: string | null;
    timeout_s: number;
    queue_size: number;
    max_audio_s: number;
    prompt: string;
    agency_prompts?: Record<string, string>;
    allow_private_hosts: boolean;
    allow_insecure_http: boolean;
};

type Config = { transcription?: Transcription; [key: string]: unknown };

const defaults: Transcription = {
    enabled: false,
    engine: "wyoming",
    wyoming: { host: "core-whisper", port: 10300, model: null },
    openai: { base_url: "https://api.openai.com", model: "whisper-1", api_key: "" },
    language: null,
    timeout_s: 60,
    queue_size: 8,
    max_audio_s: 120,
    prompt: "",
    agency_prompts: {},
    allow_private_hosts: false,
    allow_insecure_http: false,
};

function errorText(error: unknown): string {
    const body = (error as { body?: { detail?: unknown } }).body;
    const detail = body?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
        return detail
            .map((item) => String((item as { msg?: unknown }).msg ?? ""))
            .filter(Boolean)
            .join("; ");
    }
    return "Unable to save transcription settings.";
}

/** Settings for optional call transcription, with the cloud privacy warning. */
export function TranscriptionSettings() {
    const [config, setConfig] = useState<Config>();
    const [form, setForm] = useState<Transcription>(defaults);
    const [apiKey, setApiKey] = useState("");
    const [status, setStatus] = useState("");
    useEffect(() => {
        request<Config>("config")
            .then((value) => {
                setConfig(value);
                setForm({ ...defaults, ...(value.transcription ?? {}) });
            })
            .catch(() => undefined);
    }, []);
    const storedKey = form.openai.api_key === REDACTED;
    function update<K extends keyof Transcription>(key: K, value: Transcription[K]) {
        setForm((old) => ({ ...old, [key]: value }));
    }
    async function save() {
        if (!config) return;
        const transcription: Transcription = {
            ...form,
            language: form.language?.trim() || null,
            wyoming: { ...form.wyoming, model: form.wyoming.model?.trim() || null },
            openai: { ...form.openai, api_key: apiKey || form.openai.api_key },
        };
        try {
            await request("config", {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ ...config, transcription }),
            });
            setStatus("Transcription settings saved.");
        } catch (error) {
            setStatus(errorText(error));
        }
    }
    return (
        <section className="card" aria-labelledby="transcription-heading">
            <h2 id="transcription-heading">Transcription</h2>
            <p>
                Transcription is off by default. It sends the voice after the tones of each call to
                a speech-to-text server you run or choose. Transcripts are stored with the call and
                deleted with it.
            </p>
            <label htmlFor="transcription-enabled">
                <input
                    id="transcription-enabled"
                    type="checkbox"
                    checked={form.enabled}
                    disabled={!config}
                    onChange={(event) => update("enabled", event.target.checked)}
                />
                Transcribe calls
            </label>
            <label htmlFor="transcription-engine">
                Engine
                <select
                    id="transcription-engine"
                    value={form.engine}
                    onChange={(event) =>
                        update("engine", event.target.value as Transcription["engine"])
                    }
                >
                    <option value="wyoming">Wyoming (Home Assistant Whisper add-on)</option>
                    <option value="openai">OpenAI-compatible endpoint</option>
                </select>
            </label>
            {form.engine === "wyoming" ? (
                <>
                    <label htmlFor="wyoming-host">
                        Wyoming host
                        <input
                            id="wyoming-host"
                            value={form.wyoming.host}
                            onChange={(event) =>
                                update("wyoming", { ...form.wyoming, host: event.target.value })
                            }
                        />
                    </label>
                    <label htmlFor="wyoming-port">
                        Wyoming port
                        <input
                            id="wyoming-port"
                            type="number"
                            value={form.wyoming.port}
                            onChange={(event) =>
                                update("wyoming", {
                                    ...form.wyoming,
                                    port: Number(event.target.value),
                                })
                            }
                        />
                    </label>
                </>
            ) : (
                <>
                    <p role="note">
                        Privacy: with a cloud provider, call audio leaves this machine and the
                        provider receives everything said on the channel, including names and
                        addresses. Use a server on your own network when you can.
                    </p>
                    <label htmlFor="openai-base-url">
                        Base URL
                        <input
                            id="openai-base-url"
                            value={form.openai.base_url}
                            onChange={(event) =>
                                update("openai", { ...form.openai, base_url: event.target.value })
                            }
                        />
                    </label>
                    <label htmlFor="openai-model">
                        Model
                        <input
                            id="openai-model"
                            value={form.openai.model}
                            onChange={(event) =>
                                update("openai", { ...form.openai, model: event.target.value })
                            }
                        />
                    </label>
                    <label htmlFor="openai-api-key">
                        API key
                        <input
                            id="openai-api-key"
                            type="password"
                            autoComplete="off"
                            value={apiKey}
                            placeholder={storedKey ? "Saved (hidden)" : ""}
                            onChange={(event) => setApiKey(event.target.value)}
                        />
                    </label>
                </>
            )}
            <label htmlFor="transcription-language">
                Language (optional, for example en)
                <input
                    id="transcription-language"
                    value={form.language ?? ""}
                    onChange={(event) => update("language", event.target.value)}
                />
            </label>
            <label htmlFor="transcription-prompt">
                Vocabulary prompt (OpenAI-compatible only)
                <textarea
                    id="transcription-prompt"
                    value={form.prompt}
                    onChange={(event) => update("prompt", event.target.value)}
                />
            </label>
            <label htmlFor="transcription-private">
                <input
                    id="transcription-private"
                    type="checkbox"
                    checked={form.allow_private_hosts}
                    onChange={(event) => update("allow_private_hosts", event.target.checked)}
                />
                Allow a server on a private network address (add-on or LAN server)
            </label>
            <label htmlFor="transcription-http">
                <input
                    id="transcription-http"
                    type="checkbox"
                    checked={form.allow_insecure_http}
                    onChange={(event) => update("allow_insecure_http", event.target.checked)}
                />
                Allow plain HTTP for the OpenAI-compatible endpoint
            </label>
            <button type="button" disabled={!config} onClick={() => void save()}>
                Save transcription settings
            </button>
            {status && <p role="status">{status}</p>}
        </section>
    );
}
