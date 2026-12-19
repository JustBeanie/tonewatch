import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter, Route, Routes } from "react-router";
import { CallDetail, Calls } from "../src/features/calls/Calls";
import { TranscriptionSettings } from "../src/features/settings/TranscriptionSettings";

const request = vi.hoisted(() => vi.fn());
const ws = vi.hoisted(() => ({
    handlers: [] as ((message: { type: string; data?: Record<string, unknown> }) => void)[],
}));
vi.mock("../src/api/client", () => ({ request }));
vi.mock("../src/lib/ws", () => ({
    useWsEvents: (
        _topic: string,
        handler: (message: { type: string; data?: Record<string, unknown> }) => void,
    ) => {
        ws.handlers.push(handler);
    },
    useSubscription: () => undefined,
    useConnectionStatus: () => "connected",
}));

const TEXT = "Engine 5 respond to 12 Example Lane";

function detail(transcript: unknown = null) {
    return {
        id: "call-1",
        started_at: "2026-01-01T00:00:00Z",
        source_id: "radio",
        status: "recorded",
        tone_sets: [],
        recordings: [],
        alert_attempts: [],
        cad_incidents: [],
        transcript,
    };
}

function emit(message: { type: string; data?: Record<string, unknown> }) {
    act(() => {
        for (const handler of ws.handlers) handler(message);
    });
}

afterEach(() => {
    cleanup();
    vi.clearAllMocks();
    ws.handlers = [];
});

describe("call transcripts", () => {
    it("shows the stored transcript on the call detail view", async () => {
        request.mockResolvedValue(
            detail({ text: TEXT, engine: "wyoming", model: "small", language: "en" }),
        );
        render(
            <MemoryRouter initialEntries={["/calls/call-1"]}>
                <Routes>
                    <Route path="/calls/:id" element={<CallDetail />} />
                </Routes>
            </MemoryRouter>,
        );
        const section = await screen.findByRole("region", { name: "Transcript" });
        expect(section).toHaveTextContent(TEXT);
        expect(section).toHaveTextContent("wyoming (small) · en");
    });
    it("adds a transcript that arrives after the call closed", async () => {
        request.mockResolvedValue(detail());
        render(
            <MemoryRouter initialEntries={["/calls/call-1"]}>
                <Routes>
                    <Route path="/calls/:id" element={<CallDetail />} />
                </Routes>
            </MemoryRouter>,
        );
        await screen.findByText("Call call-1");
        expect(screen.queryByRole("region", { name: "Transcript" })).not.toBeInTheDocument();
        emit({ type: "call_transcribed", data: { call_id: "other", text: "ignored" } });
        emit({
            type: "call_transcribed",
            data: { call_id: "call-1", text: TEXT, engine: "openai" },
        });
        expect(await screen.findByRole("region", { name: "Transcript" })).toHaveTextContent(TEXT);
        expect(screen.queryByText("ignored")).not.toBeInTheDocument();
    });
    it("searches transcripts from the calls filter and marks transcribed calls", async () => {
        request.mockImplementation((path: string) =>
            Promise.resolve(
                path.startsWith("calls")
                    ? {
                          items: [
                              {
                                  id: "call-1",
                                  started_at: "2026-01-01T00:00:00Z",
                                  source_id: "radio",
                                  status: "recorded",
                                  has_transcript: false,
                              },
                          ],
                      }
                    : [],
            ),
        );
        render(
            <MemoryRouter>
                <Calls />
            </MemoryRouter>,
        );
        await screen.findByRole("link", { name: /radio/ });
        fireEvent.change(screen.getByLabelText("Transcript contains"), {
            target: { value: "example lane" },
        });
        fireEvent.click(screen.getByRole("button", { name: "Filter" }));
        await waitFor(() =>
            expect(request).toHaveBeenCalledWith(expect.stringContaining("q=example+lane")),
        );
        expect(screen.queryByLabelText("Transcript")).not.toBeInTheDocument();
        emit({ type: "call_transcribed", data: { call_id: "call-1", text: TEXT } });
        expect(await screen.findByLabelText("Transcript")).toBeInTheDocument();
    });
});

describe("transcription settings", () => {
    const stored = {
        live_stream: { enabled: false },
        transcription: {
            enabled: true,
            engine: "openai",
            wyoming: { host: "core-whisper", port: 10300, model: null },
            openai: {
                base_url: "https://stt.example.test",
                model: "whisper-1",
                api_key: "[REDACTED]",
            },
            language: "en",
            timeout_s: 60,
            queue_size: 8,
            max_audio_s: 120,
            prompt: "",
            agency_prompts: {},
            allow_private_hosts: false,
            allow_insecure_http: false,
        },
    };
    function body(call: unknown[]) {
        return JSON.parse(String((call[1] as RequestInit).body)) as typeof stored;
    }
    it("warns about cloud providers and keeps the stored key unless a new one is typed", async () => {
        request.mockImplementation((_path: string, init?: RequestInit) =>
            Promise.resolve(init?.method === "PUT" ? {} : stored),
        );
        render(<TranscriptionSettings />);
        expect(await screen.findByRole("note")).toHaveTextContent(/audio leaves this machine/);
        expect(screen.getByLabelText("API key")).toHaveAttribute("placeholder", "Saved (hidden)");
        fireEvent.click(screen.getByRole("button", { name: "Save transcription settings" }));
        expect(await screen.findByRole("status")).toHaveTextContent("saved");
        const first = request.mock.calls.find((call) => call[1]?.method === "PUT");
        expect(first && body(first).transcription.openai.api_key).toBe("[REDACTED]");
        expect(first && body(first).live_stream).toEqual({ enabled: false });
        request.mockClear();
        fireEvent.change(screen.getByLabelText("API key"), {
            target: { value: "sk-new-invented" },
        });
        fireEvent.click(screen.getByRole("button", { name: "Save transcription settings" }));
        await waitFor(() => expect(request).toHaveBeenCalled());
        expect(body(request.mock.calls[0] ?? []).transcription.openai.api_key).toBe(
            "sk-new-invented",
        );
    });
    it("edits the Wyoming server and reports validation errors", async () => {
        request.mockImplementation((_path: string, init?: RequestInit) =>
            init?.method === "PUT"
                ? Promise.reject(
                      Object.assign(new Error("Request failed (422)"), {
                          body: {
                              detail: [{ msg: "private-range hosts need allow_private_hosts" }],
                          },
                      }),
                  )
                : Promise.resolve({
                      transcription: { ...stored.transcription, engine: "wyoming" },
                  }),
        );
        render(<TranscriptionSettings />);
        const host = await screen.findByLabelText("Wyoming host");
        expect(screen.queryByRole("note")).not.toBeInTheDocument();
        fireEvent.change(host, { target: { value: "192.168.1.30" } });
        fireEvent.change(screen.getByLabelText("Wyoming port"), { target: { value: "10301" } });
        fireEvent.click(screen.getByLabelText(/private network address/));
        fireEvent.click(screen.getByLabelText(/plain HTTP/));
        fireEvent.change(screen.getByLabelText(/Language/), { target: { value: " " } });
        fireEvent.change(screen.getByLabelText(/Vocabulary prompt/), {
            target: { value: "Medic 12" },
        });
        fireEvent.click(screen.getByLabelText("Transcribe calls"));
        fireEvent.click(screen.getByRole("button", { name: "Save transcription settings" }));
        expect(await screen.findByRole("status")).toHaveTextContent("allow_private_hosts");
        const sent = body(request.mock.calls.find((call) => call[1]?.method === "PUT") ?? []);
        expect(sent.transcription).toMatchObject({
            enabled: false,
            wyoming: { host: "192.168.1.30", port: 10301 },
            language: null,
            prompt: "Medic 12",
            allow_private_hosts: true,
            allow_insecure_http: true,
        });
        fireEvent.change(screen.getByLabelText("Engine"), { target: { value: "openai" } });
        fireEvent.change(screen.getByLabelText("Base URL"), {
            target: { value: "https://stt.example.test/v1" },
        });
        fireEvent.change(screen.getByLabelText("Model"), { target: { value: "large-v3" } });
        expect(screen.getByRole("note")).toBeInTheDocument();
    });
    it("shows a generic error when the save fails without detail", async () => {
        request.mockImplementation((_path: string, init?: RequestInit) =>
            init?.method === "PUT" ? Promise.reject(new Error("offline")) : Promise.resolve({}),
        );
        render(<TranscriptionSettings />);
        await waitFor(() =>
            expect(screen.getByRole("button", { name: /Save transcription/ })).toBeEnabled(),
        );
        fireEvent.click(screen.getByRole("button", { name: /Save transcription/ }));
        expect(await screen.findByRole("status")).toHaveTextContent("Unable to save");
    });
});
