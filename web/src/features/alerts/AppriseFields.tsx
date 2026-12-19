export type AppriseForm = {
    url_secrets: string[];
    title_template: string;
    pre_alert_template: string;
    final_template: string;
    enriched_template: string;
    transcribed_template: string;
    include_audio: boolean;
    allow_private_hosts: boolean;
    extra_schemes: string;
};

export const initialApprise: AppriseForm = {
    url_secrets: [""],
    title_template: "ToneWatch: {agency_short} {tone_set}",
    pre_alert_template: "{agency} {tone_set} paged at {time} on {source}.",
    final_template: "{agency} {tone_set} call from {time}: {phase}.",
    enriched_template: "{incident_type} at {incident_address} ({agency}, {time}).",
    transcribed_template: "{agency} {tone_set} at {time}: {transcript}",
    include_audio: false,
    allow_private_hosts: false,
    extra_schemes: "",
};

/** Convert the form into the API body fields, dropping blank URL rows. */
export function appriseBody(form: AppriseForm) {
    return {
        ...form,
        url_secrets: form.url_secrets.map((url) => url.trim()).filter(Boolean),
        extra_schemes: form.extra_schemes
            .split(",")
            .map((scheme) => scheme.trim())
            .filter(Boolean),
    };
}

const TEMPLATES = [
    ["title_template", "Title template"],
    ["pre_alert_template", "Pre-alert template"],
    ["final_template", "Final template"],
    ["enriched_template", "CAD details template"],
    ["transcribed_template", "Transcript template"],
] as const;

type Props = {
    form: AppriseForm;
    update: <K extends keyof AppriseForm>(key: K, value: AppriseForm[K]) => void;
};
export function AppriseFields({ form, update }: Props) {
    function setUrl(index: number, value: string) {
        update(
            "url_secrets",
            form.url_secrets.map((item, position) => (position === index ? value : item)),
        );
    }
    return (
        <>
            <p>
                Apprise URLs hold service tokens. They are write-only: saved URLs show as hidden and
                are never sent back to the browser.
            </p>
            {form.url_secrets.map((url, index) => (
                <label key={index} htmlFor={`apprise-url-${index}`}>
                    Apprise URL {index + 1} (write-only)
                    <input
                        id={`apprise-url-${index}`}
                        type="password"
                        autoComplete="new-password"
                        placeholder="ntfys://ntfy.sh/your-topic"
                        value={url}
                        onChange={(event) => setUrl(index, event.target.value)}
                        required={index === 0}
                    />
                </label>
            ))}
            <button
                type="button"
                onClick={() => update("url_secrets", [...form.url_secrets, ""])}
                disabled={form.url_secrets.length >= 20}
            >
                Add URL
            </button>
            {TEMPLATES.map(([key, label]) => (
                <label key={key} htmlFor={`apprise-${key}`}>
                    {label}
                    <input
                        id={`apprise-${key}`}
                        value={form[key]}
                        onChange={(event) => update(key, event.target.value)}
                    />
                </label>
            ))}
            <p>
                Placeholders: {"{tone_set}"}, {"{agency}"}, {"{agency_short}"}, {"{time}"},{" "}
                {"{date}"}, {"{source}"}, {"{phase}"}, {"{incident_type}"}, {"{incident_address}"},{" "}
                {"{recording_link}"}.
            </p>
            <label>
                <input
                    type="checkbox"
                    checked={form.include_audio}
                    onChange={(event) => update("include_audio", event.target.checked)}
                />{" "}
                Attach the recording when the service supports it
            </label>
            <label htmlFor="apprise-extra-schemes">
                Extra schemes (comma-separated opt-in)
                <input
                    id="apprise-extra-schemes"
                    value={form.extra_schemes}
                    onChange={(event) => update("extra_schemes", event.target.value)}
                />
            </label>
            <label>
                <input
                    type="checkbox"
                    checked={form.allow_private_hosts}
                    onChange={(event) => update("allow_private_hosts", event.target.checked)}
                />{" "}
                Allow private network hosts (LAN services)
            </label>
        </>
    );
}
