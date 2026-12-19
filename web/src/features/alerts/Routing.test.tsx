import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router";
import { request } from "../../api/client";
import { Replay } from "../admin/Replay";
import { Routing, type RoutingView } from "./Routing";

vi.mock("../../api/client", () => ({ request: vi.fn() }));
const mockedRequest = vi.mocked(request);

function view(overrides: Partial<RoutingView> = {}): RoutingView {
    return {
        timezone: "America/Chicago",
        matrix: null,
        effective_matrix: [
            { tone_set: "engine", agency: null, target: "phones", phases: ["pre_alert", "final"] },
        ],
        phases: ["pre_alert", "final", "enriched"],
        tone_sets: [
            { id: "engine", name: "Engine", timezone: null, quiet_hours: [] },
            {
                id: "medic",
                name: "Medic",
                timezone: "America/Denver",
                quiet_hours: [
                    {
                        days: ["sat"],
                        start: "22:00",
                        end: "06:00",
                        action: "downgrade",
                        route_targets: [],
                    },
                ],
            },
        ],
        targets: [
            {
                id: "phones",
                name: "Phones",
                type: "apprise",
                enabled: true,
                phases: ["pre_alert", "final", "enriched"],
            },
            { id: "mesh", name: "Mesh", type: "meshtastic", enabled: false, phases: ["pre_alert"] },
        ],
        ...overrides,
    };
}

function bodyOf(path: string): unknown {
    const init = mockedRequest.mock.calls.find(
        ([called, options]) => called === path && options?.method === "PUT",
    )?.[1];
    return init ? JSON.parse(String(init.body)) : undefined;
}

function serve(current: RoutingView) {
    mockedRequest.mockImplementation(async (path) => {
        if (path === "routing" || path === "config") return current;
        return current;
    });
}

beforeEach(() => {
    mockedRequest.mockReset();
});
afterEach(() => cleanup());

describe("routing grid", () => {
    it("starts from today's routing and saves the edited matrix", async () => {
        serve(
            view({
                matrix: [
                    { tone_set: null, agency: "county", target: "mesh", phases: ["pre_alert"] },
                ],
            }),
        );
        render(<Routing />, { wrapper: MemoryRouter });
        const preAlert = await screen.findByLabelText("Engine to Phones: Pre-alert");
        expect(preAlert).toBeChecked();
        expect(screen.getByLabelText("Engine to Phones: Final")).toBeChecked();
        expect(screen.getByLabelText("Engine to Phones: Enriched")).not.toBeChecked();
        expect(screen.getByLabelText("Engine to Mesh: Final")).toBeDisabled();
        expect(screen.getByText(/Mesh \(disabled\)/)).toBeInTheDocument();
        expect(screen.getByText("1 agency rows are kept as configured.")).toBeInTheDocument();
        fireEvent.click(preAlert);
        fireEvent.click(screen.getByLabelText("Engine to Phones: Enriched"));
        fireEvent.click(screen.getByLabelText("Medic to Mesh: Pre-alert"));
        fireEvent.click(screen.getByRole("button", { name: "Save matrix" }));
        expect(await screen.findByText("Routing saved.")).toBeInTheDocument();
        expect(bodyOf("routing")).toEqual({
            timezone: "America/Chicago",
            matrix: [
                { tone_set: null, agency: "county", target: "mesh", phases: ["pre_alert"] },
                {
                    tone_set: "engine",
                    agency: null,
                    target: "phones",
                    phases: ["final", "enriched"],
                },
                { tone_set: "medic", agency: null, target: "mesh", phases: ["pre_alert"] },
            ],
        });
    });

    it("explains legacy routing and can return to it", async () => {
        serve(view());
        render(<Routing />, { wrapper: MemoryRouter });
        expect(await screen.findByText(/sends to its own alert target list/)).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: /use tone set target lists/i })).toBeNull();
        cleanup();
        mockedRequest.mockReset();
        serve(view({ matrix: [] }));
        render(<Routing />, { wrapper: MemoryRouter });
        fireEvent.click(await screen.findByRole("button", { name: /use tone set target lists/i }));
        await waitFor(() =>
            expect(bodyOf("routing")).toEqual({ timezone: "America/Chicago", matrix: null }),
        );
    });

    it("shows the server's reason when a save is rejected", async () => {
        mockedRequest.mockImplementation(async (_path, init) => {
            if (init?.method === "PUT")
                throw Object.assign(new Error("bad"), {
                    status: 422,
                    body: { detail: "routing matrix references missing alert target x" },
                });
            return view();
        });
        render(<Routing />, { wrapper: MemoryRouter });
        fireEvent.click(await screen.findByRole("button", { name: "Save matrix" }));
        expect(await screen.findByText(/missing alert target x/)).toBeInTheDocument();
    });

    it("reports a load failure", async () => {
        mockedRequest.mockImplementation(async () => {
            throw new Error("down");
        });
        render(<Routing />, { wrapper: MemoryRouter });
        expect(await screen.findByRole("alert")).toHaveTextContent("Unable to load routing.");
    });
});

describe("quiet hours editor", () => {
    it("adds a route window and saves it with the tone set timezone", async () => {
        serve(view());
        render(<Routing />, { wrapper: MemoryRouter });
        const section = await screen.findByRole("region", { name: "Quiet hours: Engine" });
        fireEvent.change(within(section).getByLabelText(/Timezone/), {
            target: { value: "America/New_York" },
        });
        fireEvent.click(within(section).getByRole("button", { name: "Add window" }));
        fireEvent.click(within(section).getByLabelText("Window 1 sun"));
        fireEvent.change(within(section).getByLabelText("Window 1 start"), {
            target: { value: "23:00" },
        });
        fireEvent.change(within(section).getByLabelText("Window 1 end"), {
            target: { value: "05:30" },
        });
        fireEvent.change(within(section).getByLabelText("Window 1 action"), {
            target: { value: "route" },
        });
        fireEvent.click(within(section).getByLabelText("Window 1 route to Mesh"));
        fireEvent.click(within(section).getByRole("button", { name: "Save quiet hours" }));
        expect(await within(section).findByText("Quiet hours saved.")).toBeInTheDocument();
        expect(bodyOf("tonesets/engine/quiet-hours")).toEqual({
            timezone: "America/New_York",
            quiet_hours: [
                {
                    days: ["mon", "tue", "wed", "thu", "fri", "sat"],
                    start: "23:00",
                    end: "05:30",
                    action: "route",
                    route_targets: ["mesh"],
                },
            ],
        });
    });

    it("edits another tone set, removes a window and clears the timezone", async () => {
        serve(view());
        render(<Routing />, { wrapper: MemoryRouter });
        fireEvent.change(await screen.findByLabelText("Quiet hours for"), {
            target: { value: "medic" },
        });
        const section = await screen.findByRole("region", { name: "Quiet hours: Medic" });
        expect(within(section).getByLabelText(/Timezone/)).toHaveValue("America/Denver");
        expect(within(section).getByLabelText("Window 1 action")).toHaveValue("downgrade");
        expect(within(section).queryByLabelText("Window 1 route to Mesh")).toBeNull();
        fireEvent.change(within(section).getByLabelText(/Timezone/), { target: { value: " " } });
        fireEvent.click(within(section).getByRole("button", { name: "Remove window 1" }));
        fireEvent.click(within(section).getByRole("button", { name: "Save quiet hours" }));
        await waitFor(() =>
            expect(bodyOf("tonesets/medic/quiet-hours")).toEqual({
                timezone: null,
                quiet_hours: [],
            }),
        );
    });

    it("keeps route targets only for route windows and shows save errors", async () => {
        mockedRequest.mockImplementation(async (_path, init) => {
            if (init?.method === "PUT") throw new Error("offline");
            return view();
        });
        render(<Routing />, { wrapper: MemoryRouter });
        const section = await screen.findByRole("region", { name: "Quiet hours: Engine" });
        fireEvent.click(within(section).getByRole("button", { name: "Add window" }));
        fireEvent.change(within(section).getByLabelText("Window 1 action"), {
            target: { value: "route" },
        });
        fireEvent.click(within(section).getByLabelText("Window 1 route to Phones"));
        fireEvent.click(within(section).getByLabelText("Window 1 route to Phones"));
        fireEvent.change(within(section).getByLabelText("Window 1 action"), {
            target: { value: "suppress" },
        });
        fireEvent.click(within(section).getByRole("button", { name: "Save quiet hours" }));
        expect(await within(section).findByText("Unable to save routing.")).toBeInTheDocument();
        const body = bodyOf("tonesets/engine/quiet-hours") as { quiet_hours: unknown[] };
        expect(body.quiet_hours).toEqual([
            {
                days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
                start: "22:00",
                end: "06:00",
                action: "suppress",
                route_targets: [],
            },
        ]);
    });
});

describe("replay would-fire column", () => {
    it("sends the alert time and lists the targets each phase would reach", async () => {
        mockedRequest.mockImplementation(async (path) => {
            if (path === "config") return { tone_sets: [] };
            return {
                items: [
                    {
                        id: "upload-1",
                        draft: [{ toneset_id: "engine", detection_times: [1] }],
                        classification: "would_detect",
                        would_fire: {
                            pre_alert: [{ target: "phones", mode: "downgrade", reason: "matrix" }],
                            closed: [],
                        },
                    },
                ],
                summary: { would_detect: 1 },
                audio_seconds: 1,
                audio_cap_seconds: 600,
                limitations: [],
            };
        });
        render(<Replay />, { wrapper: MemoryRouter });
        await waitFor(() => expect(mockedRequest).toHaveBeenCalledWith("config"));
        fireEvent.change(screen.getByLabelText(/Alert time for quiet hours/), {
            target: { value: "2026-12-19T02:00" },
        });
        fireEvent.click(screen.getByRole("button", { name: /run replay/i }));
        expect(
            await screen.findByText("pre_alert: phones (downgraded); closed: none"),
        ).toBeInTheDocument();
        const init = mockedRequest.mock.calls.find(([path]) => path === "admin/replay")?.[1];
        const sent = JSON.parse(String(init?.body)) as { routing_at: string };
        expect(new Date(sent.routing_at).getTime()).toBe(new Date("2026-12-19T02:00").getTime());
    });
});
