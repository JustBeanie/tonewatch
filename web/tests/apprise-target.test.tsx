import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../src/App";
import { appriseBody, initialApprise } from "../src/features/alerts/AppriseFields";

function json(value: unknown, status = 200) {
    return Promise.resolve(
        new Response(JSON.stringify(value), {
            status,
            headers: { "Content-Type": "application/json" },
        }),
    );
}

function alertsPage(
    fetchImpl: (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>,
) {
    vi.spyOn(globalThis, "fetch").mockImplementation(fetchImpl);
    history.pushState({}, "", "/alerts");
    render(<App />);
}

afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
});

describe("Apprise alert target form", () => {
    it("renders write-only URL fields, templates, and the opt-in controls", () => {
        alertsPage(() => json([]));
        fireEvent.change(screen.getByLabelText("Type"), { target: { value: "apprise" } });
        const url = screen.getByLabelText("Apprise URL 1 (write-only)");
        expect(url).toHaveAttribute("type", "password");
        expect(url).toHaveAttribute("autocomplete", "new-password");
        expect(url).toBeRequired();
        expect(screen.getByLabelText("Pre-alert template")).toHaveValue(
            initialApprise.pre_alert_template,
        );
        expect(screen.getByLabelText("Final template")).toBeInTheDocument();
        expect(screen.getByLabelText("CAD details template")).toBeInTheDocument();
        expect(screen.getByLabelText(/Attach the recording/)).not.toBeChecked();
        expect(screen.getByLabelText(/Allow private network hosts/)).not.toBeChecked();
        fireEvent.click(screen.getByRole("button", { name: "Add URL" }));
        const second = screen.getByLabelText("Apprise URL 2 (write-only)");
        expect(second).toHaveAttribute("type", "password");
        expect(second).not.toBeRequired();
    });

    it("posts the Apprise body and shows saved URLs only as hidden", async () => {
        const posted: Record<string, unknown>[] = [];
        let saved: unknown[] = [];
        alertsPage((input, init) => {
            if (String(input).endsWith("alert-targets") && init?.method === "POST") {
                const body = JSON.parse(String(init.body)) as Record<string, unknown>;
                posted.push(body);
                saved = [{ ...body, url_secrets: "[REDACTED]" }];
                return json(saved[0], 201);
            }
            return json(saved);
        });
        fireEvent.change(screen.getByLabelText("Name"), { target: { value: "Phones" } });
        fireEvent.change(screen.getByLabelText("Type"), { target: { value: "apprise" } });
        fireEvent.change(screen.getByLabelText("Apprise URL 1 (write-only)"), {
            target: { value: " ntfys://ntfy.example.test/invented-topic " },
        });
        fireEvent.click(screen.getByRole("button", { name: "Add URL" }));
        fireEvent.change(screen.getByLabelText("Title template"), {
            target: { value: "Page {tone_set}" },
        });
        fireEvent.change(screen.getByLabelText(/Extra schemes/), {
            target: { value: "json, ntfy" },
        });
        fireEvent.click(screen.getByLabelText(/Attach the recording/));
        fireEvent.click(screen.getByRole("button", { name: "Save target" }));
        await waitFor(() => expect(posted).toHaveLength(1));
        expect(posted[0]).toMatchObject({
            type: "apprise",
            name: "Phones",
            url_secrets: ["ntfys://ntfy.example.test/invented-topic"],
            title_template: "Page {tone_set}",
            extra_schemes: ["json", "ntfy"],
            include_audio: true,
            allow_private_hosts: false,
        });
        expect(await screen.findByText(/URLs set \(hidden\)/)).toBeInTheDocument();
        expect(screen.queryByText(/invented-topic/)).not.toBeInTheDocument();
    });

    it("send test reports the server result for an Apprise target", async () => {
        alertsPage((input) =>
            String(input).endsWith("/test")
                ? json({ ok: false, error: "url 1: destination address is blocked" })
                : json([
                      { id: "phones", name: "Phones", type: "apprise", url_secrets: "[REDACTED]" },
                  ]),
        );
        fireEvent.click(await screen.findByRole("button", { name: "Send test" }));
        expect(await screen.findByText("url 1: destination address is blocked")).toBeVisible();
    });

    it("drops blank URL rows and empty schemes from the request body", () => {
        expect(
            appriseBody({
                ...initialApprise,
                url_secrets: ["", " tgram://x/y "],
                extra_schemes: " , ",
            }),
        ).toMatchObject({ url_secrets: ["tgram://x/y"], extra_schemes: [] });
    });
});
