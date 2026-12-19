import { useEffect, useState } from "react";
import { request } from "../../api/client";

type Phase = "pre_alert" | "final" | "enriched";
type Cell = { tone_set: string | null; agency: string | null; target: string; phases: Phase[] };
type Window = {
    days: string[];
    start: string;
    end: string;
    action: "suppress" | "downgrade" | "route";
    route_targets: string[];
};
type RoutingToneSet = {
    id: string;
    name: string;
    timezone: string | null;
    quiet_hours: Window[];
};
type Target = { id: string; name: string; type: string; enabled: boolean; phases: Phase[] };
export type RoutingView = {
    timezone: string | null;
    matrix: Cell[] | null;
    effective_matrix: Cell[];
    phases: Phase[];
    tone_sets: RoutingToneSet[];
    targets: Target[];
};

const phaseLabels: Record<Phase, string> = {
    pre_alert: "Pre-alert",
    final: "Final",
    enriched: "Enriched",
};
const days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"];
const key = (toneSet: string, target: string) => `${toneSet}\u0000${target}`;

function errorMessage(reason: unknown): string {
    const detail = (reason as { body?: { detail?: unknown } }).body?.detail;
    return typeof detail === "string" ? detail : "Unable to save routing.";
}

function toCells(view: RoutingView): Record<string, Phase[]> {
    const cells: Record<string, Phase[]> = {};
    for (const cell of view.effective_matrix)
        if (cell.tone_set) cells[key(cell.tone_set, cell.target)] = cell.phases;
    return cells;
}

export function RoutingGrid({ view, onSaved }: { view: RoutingView; onSaved: () => void }) {
    const [cells, setCells] = useState<Record<string, Phase[]>>(() => toCells(view));
    const [message, setMessage] = useState("");
    // Follow a reloaded view during render, not in an effect: an effect could flush
    // after the first click and overwrite it.
    const [shown, setShown] = useState(view);
    if (view !== shown) {
        setShown(view);
        setCells(toCells(view));
    }
    function toggle(toneSet: string, target: string, phase: Phase) {
        setCells((current) => {
            const existing = current[key(toneSet, target)] ?? [];
            const next = existing.includes(phase)
                ? existing.filter((item) => item !== phase)
                : view.phases.filter((item) => item === phase || existing.includes(item));
            return { ...current, [key(toneSet, target)]: next };
        });
    }
    async function save(matrix: Cell[] | null) {
        setMessage("");
        try {
            await request("routing", {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ timezone: view.timezone, matrix }),
            });
            setMessage("Routing saved.");
            onSaved();
        } catch (reason) {
            setMessage(errorMessage(reason));
        }
    }
    const agencyCells = (view.matrix ?? []).filter((cell) => cell.agency !== null);
    const gridCells = (): Cell[] =>
        view.tone_sets.flatMap((toneSet) =>
            view.targets
                .map((target) => ({
                    tone_set: toneSet.id,
                    agency: null,
                    target: target.id,
                    phases: cells[key(toneSet.id, target.id)] ?? [],
                }))
                .filter((cell) => cell.phases.length > 0),
        );
    return (
        <section className="card" aria-labelledby="routing-matrix-heading">
            <h2 id="routing-matrix-heading">Routing matrix</h2>
            <p>
                {view.matrix === null
                    ? "Each tone set sends to its own alert target list. Saving the grid turns it into a matrix."
                    : "The matrix decides which targets each tone set pages."}
            </p>
            {agencyCells.length > 0 && (
                <p>{agencyCells.length} agency rows are kept as configured.</p>
            )}
            <table>
                <caption>Tone sets (rows) by alert targets (columns)</caption>
                <thead>
                    <tr>
                        <th scope="col">Tone set</th>
                        {view.targets.map((target) => (
                            <th scope="col" key={target.id}>
                                {target.name}
                                {!target.enabled && " (disabled)"}
                            </th>
                        ))}
                    </tr>
                </thead>
                <tbody>
                    {view.tone_sets.map((toneSet) => (
                        <tr key={toneSet.id}>
                            <th scope="row">{toneSet.name}</th>
                            {view.targets.map((target) => (
                                <td key={target.id}>
                                    {view.phases.map((phase) => (
                                        <label key={phase} title={phaseLabels[phase]}>
                                            <input
                                                type="checkbox"
                                                aria-label={`${toneSet.name} to ${target.name}: ${phaseLabels[phase]}`}
                                                checked={(
                                                    cells[key(toneSet.id, target.id)] ?? []
                                                ).includes(phase)}
                                                disabled={!target.phases.includes(phase)}
                                                onChange={() =>
                                                    toggle(toneSet.id, target.id, phase)
                                                }
                                            />
                                            {phaseLabels[phase]}
                                        </label>
                                    ))}
                                </td>
                            ))}
                        </tr>
                    ))}
                </tbody>
            </table>
            <button onClick={() => void save([...agencyCells, ...gridCells()])}>Save matrix</button>
            {view.matrix !== null && (
                <button className="secondary" onClick={() => void save(null)}>
                    Use tone set target lists
                </button>
            )}
            {message && <p role="status">{message}</p>}
        </section>
    );
}

const emptyWindow: Window = {
    days: [...days],
    start: "22:00",
    end: "06:00",
    action: "suppress",
    route_targets: [],
};

export function QuietHoursEditor({
    toneSet,
    targets,
    onSaved,
}: {
    toneSet: RoutingToneSet;
    targets: Target[];
    onSaved: () => void;
}) {
    const [timezone, setTimezone] = useState(toneSet.timezone ?? "");
    const [windows, setWindows] = useState<Window[]>(toneSet.quiet_hours);
    const [message, setMessage] = useState("");
    const update = (index: number, next: Partial<Window>) =>
        setWindows((items) => items.map((item, i) => (i === index ? { ...item, ...next } : item)));
    const toggleIn = (values: string[], value: string) =>
        values.includes(value) ? values.filter((item) => item !== value) : [...values, value];
    async function save() {
        setMessage("");
        try {
            await request(`tonesets/${toneSet.id}/quiet-hours`, {
                method: "PUT",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    timezone: timezone.trim() || null,
                    quiet_hours: windows.map((item) => ({
                        ...item,
                        route_targets: item.action === "route" ? item.route_targets : [],
                    })),
                }),
            });
            setMessage("Quiet hours saved.");
            onSaved();
        } catch (reason) {
            setMessage(errorMessage(reason));
        }
    }
    return (
        <section className="card" aria-labelledby={`quiet-${toneSet.id}`}>
            <h2 id={`quiet-${toneSet.id}`}>Quiet hours: {toneSet.name}</h2>
            <label>
                Timezone (IANA name, blank for the default)
                <input value={timezone} onChange={(event) => setTimezone(event.target.value)} />
            </label>
            {windows.map((window, index) => (
                <fieldset key={index}>
                    <legend>Window {index + 1}</legend>
                    {days.map((day) => (
                        <label key={day}>
                            <input
                                type="checkbox"
                                aria-label={`Window ${index + 1} ${day}`}
                                checked={window.days.includes(day)}
                                onChange={() => update(index, { days: toggleIn(window.days, day) })}
                            />
                            {day}
                        </label>
                    ))}
                    <label>
                        Window {index + 1} start
                        <input
                            type="time"
                            value={window.start}
                            onChange={(event) => update(index, { start: event.target.value })}
                        />
                    </label>
                    <label>
                        Window {index + 1} end
                        <input
                            type="time"
                            value={window.end}
                            onChange={(event) => update(index, { end: event.target.value })}
                        />
                    </label>
                    <label>
                        Window {index + 1} action
                        <select
                            value={window.action}
                            onChange={(event) =>
                                update(index, { action: event.target.value as Window["action"] })
                            }
                        >
                            <option value="suppress">Suppress</option>
                            <option value="downgrade">Downgrade (no audio)</option>
                            <option value="route">Route to other targets</option>
                        </select>
                    </label>
                    {window.action === "route" &&
                        targets.map((target) => (
                            <label key={target.id}>
                                <input
                                    type="checkbox"
                                    aria-label={`Window ${index + 1} route to ${target.name}`}
                                    checked={window.route_targets.includes(target.id)}
                                    onChange={() =>
                                        update(index, {
                                            route_targets: toggleIn(
                                                window.route_targets,
                                                target.id,
                                            ),
                                        })
                                    }
                                />
                                {target.name}
                            </label>
                        ))}
                    <button
                        className="danger"
                        onClick={() => setWindows((items) => items.filter((_, i) => i !== index))}
                    >
                        Remove window {index + 1}
                    </button>
                </fieldset>
            ))}
            <button
                className="secondary"
                onClick={() => setWindows((items) => [...items, { ...emptyWindow }])}
            >
                Add window
            </button>
            <button onClick={() => void save()}>Save quiet hours</button>
            {message && <p role="status">{message}</p>}
        </section>
    );
}

export function Routing() {
    const [view, setView] = useState<RoutingView | null>(null);
    const [selected, setSelected] = useState("");
    const [error, setError] = useState("");
    const reload = () =>
        request<RoutingView>("routing")
            .then((value) => {
                setView(value);
                setSelected((current) => current || value.tone_sets[0]?.id || "");
            })
            .catch(() => setError("Unable to load routing."));
    useEffect(() => {
        void reload();
    }, []);
    const toneSet = view?.tone_sets.find((item) => item.id === selected);
    return (
        <>
            <h1>Alert routing</h1>
            {error && <p role="alert">{error}</p>}
            {view && <RoutingGrid view={view} onSaved={() => void reload()} />}
            {view && view.tone_sets.length > 0 && (
                <label>
                    Quiet hours for
                    <select value={selected} onChange={(event) => setSelected(event.target.value)}>
                        {view.tone_sets.map((item) => (
                            <option key={item.id} value={item.id}>
                                {item.name}
                            </option>
                        ))}
                    </select>
                </label>
            )}
            {view && toneSet && (
                <QuietHoursEditor
                    // Remount per tone set instead of syncing state from props in an
                    // effect, which could overwrite an edit made before it flushed.
                    key={toneSet.id}
                    toneSet={toneSet}
                    targets={view.targets}
                    onSaved={() => void reload()}
                />
            )}
        </>
    );
}
