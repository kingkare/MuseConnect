import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  AudioLines, CircleCheck, Copy, KeyRound, LoaderCircle, Mic, Network, Plug, RadioTower,
  RotateCcw, Save, SquareTerminal, Timer, Undo2, Volume2, Waypoints,
} from "lucide-react";
import { AlertDialog, Dialog } from "radix-ui";
import { copyText } from "@/components/console/copy";
import { Badge, Busy, Trouble, type Notify } from "@/components/console/primitives";
import { ConsoleSelect } from "@/components/console/select";
import { Button } from "@/components/motion/button/base";
import { Input } from "@/components/motion/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/motion/tabs";
import { useResource } from "@/hooks/use-resource";
import { ApiError, errorText, type ConsoleApi } from "@/lib/api";
import { channelState, imChannels, imPlatforms, isImChannel } from "@/lib/channels";
import type { ChannelStatus, ImChannel, SettingsUpdateResponse, SettingsView, TtsProvider } from "@/lib/contracts";
import { fileSize } from "@/lib/presentation";
import {
  accessFields, apiSettingsFields, enabledField, isSettingFieldVisible, isSettingsSection, readSection,
  settingField, settingsFields, settingsPatch, settingsSectionLabel,
  ttsFieldsFor, ttsPreviewVoice, ttsProviderLabels,
  type SettingChange, type SettingField, type SettingIssue, type SettingValue, type SettingsEdits, type SettingsSection,
} from "@/lib/settings-fields";

const tabs = [
  { id: "im", label: "IM 平台", icon: Waypoints },
  { id: "voice", label: "语音与多模态", icon: AudioLines },
  { id: "muse", label: "Muse 行为", icon: Timer },
  { id: "tools", label: "ACP 与更新", icon: SquareTerminal },
  { id: "api", label: "API 兼容", icon: Plug },
] as const;
const fieldClasses = { label: "settings-field-label", field: "settings-input-surface", input: "settings-input-text" };
const tabLabels = { scrollLeft: "向左浏览设置分类", scrollRight: "向右浏览设置分类" };
const sttFields = settingsFields.voice.filter(({ key }) => key.startsWith("stt_"));
const apiGroups = [
  { id: "files", title: "文件上传", fields: apiSettingsFields.files },
  { id: "tools", title: "工具调用", fields: apiSettingsFields.tools },
  { id: "sessions", title: "会话与稳定性", fields: apiSettingsFields.sessions },
] as const;
const defaultTtsTestText = "你好，这是 MuseConnect 语音合成测试。";
type Tab = typeof tabs[number]["id"];
type Operation = "save" | "reset";

interface Editor {
  view: SettingsView;
  edits: SettingsEdits;
  busy: boolean;
  issue?: SettingIssue;
  change: (section: SettingsSection, field: SettingField, value?: SettingValue) => void;
}

const fieldId = (section: SettingsSection, key: string) => `settings-${section}-${key}`;
const sectionNames = (sections: string[]) => [...new Set(sections)].map(settingsSectionLabel).join("、");

function SecretField({ id, field, configured, mask, edit, busy, onChange, error, action }: {
  id: string; field: Extract<SettingField, { kind: "secret" }>; configured: boolean; mask: string; edit?: SettingValue;
  busy: boolean; onChange: (value?: SettingValue) => void; error?: string; action?: ReactNode;
}) {
  const [focused, setFocused] = useState(false);
  const clearing = configured && edit === "";
  // Only the server's mask is displayed for an existing secret; empty input is
  // a no-op unless the user chooses the explicit clear action. While focused,
  // keep the mask out of the editable value so it can't be partially replaced.
  const value = typeof edit === "string" ? edit : configured && !focused ? mask : "";
  const changeText = (text: string) => onChange(text.trim() && text !== mask ? text : undefined);
  const input = <Input id={id} name={field.key} label={field.label} type="password" value={value} readOnly={busy}
      placeholder={configured && edit === undefined && focused ? mask : undefined}
      classNames={fieldClasses} autoComplete="new-password" autoCapitalize="off" spellCheck={false} error={error}
      aria-describedby={[configured ? `${id}-state` : "", field.hint ? `${id}-help` : "", error ? `${id}-error` : ""].filter(Boolean).join(" ") || undefined}
      onFocus={() => setFocused(true)} onBlur={() => setFocused(false)}
      onChange={changeText} onPaste={field.multiple ? (event) => {
        const pasted = event.clipboardData.getData("text");
        if (busy || !/[\r\n]/.test(pasted)) return;
        // Password inputs strip line breaks. Keep pasted key lists separated.
        event.preventDefault();
        const input = event.currentTarget;
        changeText(input.value.slice(0, input.selectionStart ?? 0) + pasted.trim().replace(/[\r\n]+/g, ",")
          + input.value.slice(input.selectionEnd ?? input.value.length));
      } : undefined} />;
  return <div className={field.wide ? "settings-secret settings-field-wide" : "settings-secret"}>
    {action ? <div className="settings-secret-entry">{input}{action}</div> : input}
    {configured && <div className="settings-secret-state">
      <p id={`${id}-state`} aria-live="polite"><KeyRound size={13} aria-hidden="true" />
        {clearing ? "保存后清除" : edit ? "保存后替换" : "已配置（留空不改或输入新密钥覆盖）"}
      </p>
      <Button variant="ghost" size="sm" className="settings-secret-clear" disabled={busy}
        aria-label={`${clearing ? "撤销清除" : "清除"} ${field.label}`}
        onClick={() => onChange(clearing ? undefined : "")}>
        {clearing ? "撤销清除" : "清除"}
      </Button>
    </div>}
    {field.hint && <p className="settings-field-hint" id={`${id}-help`}>{field.hint}</p>}
  </div>;
}

function Field({ section, field, editor, secretAction }: {
  section: SettingsSection; field: SettingField; editor: Editor; secretAction?: ReactNode;
}) {
  const { view, edits, busy, issue, change } = editor;
  const id = fieldId(section, field.key);
  const saved = readSection(view, section);
  const edit = edits[section]?.[field.key];
  const value = edit ?? saved[field.key];
  const error = issue?.section === section && issue.key === field.key ? issue.message : undefined;
  const set = (next?: SettingValue) => change(section, field, next);
  if (!isSettingFieldVisible(field, saved, edits[section])) return null;
  if (field.kind === "secret") {
    return <SecretField id={id} field={field} configured={saved[`has_${field.key}`] === true}
      edit={edit} mask={view.secret_mask} busy={busy} onChange={set} error={error} action={secretAction} />;
  }
  let hint = field.hint;
  if (field.kind === "number" && field.unit === "bytes") {
    const bytes = Number(value);
    if (Number.isInteger(bytes) && bytes >= field.min && bytes <= field.max) {
      hint = [fileSize(bytes), hint].filter(Boolean).join(" · ");
    }
  }
  const describedBy = [hint ? `${id}-help` : "", error ? `${id}-error` : ""].filter(Boolean).join(" ") || undefined;
  if (field.kind === "switch") {
    const toggle = <Button id={id} name={field.key} variant="ghost" role="switch" aria-checked={value === true}
      aria-invalid={!!error || undefined} aria-describedby={describedBy}
      className="settings-switch" disabled={busy} onClick={() => set(value !== true)}>
      <span>{field.label}</span><span className="settings-switch-track" aria-hidden="true"><span /></span>
    </Button>;
    if (!describedBy) return toggle;
    return <div className="settings-field">
      {toggle}
      {hint && <p className="settings-field-hint" id={`${id}-help`}>{hint}</p>}
      {error && <span className="field-error" id={`${id}-error`} role="alert">{error}</span>}
    </div>;
  }

  const presets = field.kind === "text" ? field.presets : undefined;
  const wide = field.wide || presets || field.kind === "textarea";
  return <div className={wide ? "settings-field settings-field-wide" : "settings-field"}>
    {field.kind === "select" ? <>
      <ConsoleSelect id={id} name={field.key} label={field.label} value={String(value)} options={field.options}
        disabled={busy} invalid={!!error} describedBy={describedBy} onChange={set} />
      {error && <span className="field-error" id={`${id}-error`} role="alert">{error}</span>}
    </> : field.kind === "textarea" ? <>
      <label className="settings-field-label" htmlFor={id}>{field.label}</label>
      <textarea id={id} name={field.key} className="settings-input-surface settings-input-text" rows={3}
        value={String(value ?? "")} placeholder={field.placeholder} readOnly={busy}
        autoComplete="off" autoCapitalize="off" spellCheck={false}
        aria-invalid={!!error || undefined} aria-describedby={describedBy} onChange={(event) => set(event.target.value)} />
      {error && <span className="field-error" id={`${id}-error`} role="alert">{error}</span>}
    </> : <Input id={id} name={field.key} label={field.label} value={String(value ?? "")} readOnly={busy}
      classNames={fieldClasses} autoComplete="off" autoCapitalize="off" spellCheck={false}
      error={error} aria-describedby={describedBy} onChange={set}
      {...(field.kind === "number"
        ? { type: "number", min: field.min, max: field.max, step: field.integer ? 1 : "any", inputMode: field.integer ? "numeric" as const : "decimal" as const }
        : { placeholder: field.kind === "text" ? field.placeholder : undefined })} />}
    {hint && <p className="settings-field-hint" id={`${id}-help`}>{hint}</p>}
    {presets && <div className="settings-presets" role="group" aria-label={`${field.label}预设`}>
      {presets.map((preset) => <Button key={preset} variant="outline" size="sm" className="settings-preset"
        aria-pressed={value === preset} disabled={busy} onClick={() => set(preset)}>{preset}</Button>)}
    </div>}
  </div>;
}

function Fields({ section, editor, fields = settingsFields[section] }: {
  section: SettingsSection; editor: Editor; fields?: readonly SettingField[];
}) {
  return <div className="settings-fields">
    {fields.map((field) => <Field key={field.key} section={section} field={field} editor={editor} />)}
  </div>;
}

function SettingsPanel({ id, title, icon: Icon, action, children }: {
  id: string; title: string; icon: typeof Mic; action?: ReactNode; children: ReactNode;
}) {
  const heading = <div className="section-heading"><Icon size={19} aria-hidden="true" /><h2 id={id}>{title}</h2></div>;
  return <section className="panel settings-panel" aria-labelledby={id}>
    {action ? <header className="settings-panel-heading">{heading}{action}</header> : heading}
    {children}
  </section>;
}

function ApiSettingsPanel({ editor, notify }: { editor: Editor; notify: Notify }) {
  const [showGenerated, setShowGenerated] = useState(false);
  const draft = editor.edits.api?.keys;
  const generated = showGenerated && typeof draft === "string" && draft;
  const keyEditor: Editor = { ...editor, change(section, field, value) {
    setShowGenerated(false);
    editor.change(section, field, value);
  } };

  function generate() {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    const key = "sk-muse-" + Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
    editor.change("api", apiSettingsFields.keys, key);
    setShowGenerated(true);
  }

  return <SettingsPanel id="settings-api-title" title="API 兼容（2API）" icon={Plug}
    action={<Field section="api" field={apiSettingsFields.enabled} editor={editor} />}>
    <div className="settings-fields">
      <Field section="api" field={apiSettingsFields.keys} editor={keyEditor}
        secretAction={<Button variant="outline" size="sm" className="action-button" disabled={editor.busy} onClick={generate}>
          <KeyRound size={15} aria-hidden="true" />生成密钥
        </Button>} />
      {generated && <div className="settings-generated-key settings-field-wide">
        <div>
          <p role="status">请立即复制，保存后将被遮盖</p>
          <code className="technical">{generated}</code>
        </div>
        <Button variant="outline" size="sm" className="action-button" aria-label="复制生成的 API 密钥"
          onClick={() => void copyText(generated, "已复制 API 密钥", notify)}>
          <Copy size={14} aria-hidden="true" />复制
        </Button>
      </div>}
      {apiSettingsFields.basics.map((field) => <Field key={field.key} section="api" field={field} editor={editor} />)}
    </div>
    {apiGroups.map(({ id, title, fields }) => <section key={id} className="settings-api-group"
      data-group={id} aria-labelledby={`settings-api-${id}-title`}>
      <h3 id={`settings-api-${id}-title`}>{title}</h3>
      <Fields section="api" editor={editor} fields={fields} />
    </section>)}
  </SettingsPanel>;
}

type TtsPreview = { audioUrl: string; summary: string } | { error: string; authFailed?: boolean };

function TtsPanel({ api, editor }: { api: ConsoleApi; editor: Editor }) {
  const { view, edits, busy } = editor;
  const provider = (edits.voice?.tts_provider ?? readSection(view, "voice").tts_provider) as TtsProvider;
  const [text, setText] = useState(defaultTtsTestText);
  const [testing, setTesting] = useState(false);
  const [preview, setPreview] = useState<TtsPreview>();
  const revision = useRef(0);
  const clearPreview = useCallback(() => {
    revision.current += 1;
    setPreview(undefined);
  }, []);
  useEffect(clearPreview, [view.voice, edits.voice, clearPreview]);

  async function test() {
    if (busy || testing) return;
    const currentRevision = revision.current;
    setTesting(true);
    setPreview(undefined);
    try {
      const result = await api.testTts({ text: text.trim() || defaultTtsTestText, voice: ttsPreviewVoice(view, edits.voice) });
      if (currentRevision !== revision.current) return;
      if (!result.ok) {
        setPreview({ error: result.error || (result.auth_failed ? "请检查 TTS API Key。" : "试听测试失败，请重试。"), authFailed: result.auth_failed });
        return;
      }
      const audioUrl = api.mediaUrl(result.audio_url);
      if (!audioUrl) {
        setPreview({ error: "未收到可播放的试听音频，请重试。" });
        return;
      }
      const summary = [
        ttsProviderLabels[result.provider], result.model, `${result.duration_ms}\u00a0ms`,
        result.size_bytes == null ? "" : fileSize(result.size_bytes).replace(" ", "\u00a0"),
      ].filter(Boolean).join(" ·\u00a0");
      setPreview({ audioUrl, summary });
    } catch (failure) {
      if (currentRevision === revision.current) setPreview({ error: errorText(failure, "试听测试失败，请重试。") });
    } finally {
      setTesting(false);
    }
  }

  const TestIcon = testing ? LoaderCircle : Volume2;
  const audio = preview && "audioUrl" in preview ? preview : undefined;
  return <SettingsPanel id="settings-tts-title" title="语音合成 · TTS" icon={Volume2}>
    <Fields section="voice" editor={editor} fields={ttsFieldsFor(provider)} />
    <div className="settings-tts-test" role="group" aria-label="语音合成试听">
      <div className="settings-tts-test-controls">
        <Input className="settings-tts-test-input" classNames={fieldClasses} label="试听文本" value={text}
          placeholder={defaultTtsTestText} onChange={(value) => { setText(value); clearPreview(); }}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.nativeEvent.isComposing) return;
            event.preventDefault();
            void test();
          }} />
        <Button type="button" variant="outline" size="sm" className="action-button" disabled={busy || testing}
          aria-busy={testing} onClick={() => void test()}>
          <TestIcon size={15} className={testing ? "motion-safe:animate-spin" : ""} aria-hidden="true" />试听测试
        </Button>
      </div>
      <p className={audio ? "settings-tts-test-success" : "sr-only"} role="status">
        {audio ? <><CircleCheck size={16} aria-hidden="true" /><span>{audio.summary}</span></>
          : testing ? "正在生成试听音频" : null}
      </p>
      {preview && "error" in preview && <Trouble>
        {preview.authFailed && <strong>TTS 鉴权失败 · </strong>}{preview.error}
      </Trouble>}
      {audio && <audio controls preload="metadata" src={audio.audioUrl} aria-label="试听音频"
        onError={() => setPreview({ error: "试听音频加载失败，请重新试听。" })} />}
    </div>
  </SettingsPanel>;
}

function WebhookAddress({ path, notify }: { path: string; notify: Notify }) {
  const url = location.origin + path;
  return <div className="settings-webhook">
    <div><span className="settings-field-label">Webhook URL</span><code className="technical">{url}</code></div>
    <Button variant="outline" size="sm" className="action-button" aria-label="复制 Webhook URL"
      onClick={() => void copyText(url, "已复制 Webhook URL", notify)}><Copy size={14} aria-hidden="true" />复制</Button>
  </div>;
}

function PlatformEditor({ platform, onSelect, channels, editor, notify }: {
  platform: ImChannel; onSelect: (platform: ImChannel) => void;
  channels?: ChannelStatus[]; editor: Editor; notify: Notify;
}) {
  const { view, edits } = editor;
  const { label, protocol, icon: Icon } = imPlatforms[platform];
  const saved = readSection(view, platform);
  const mode = edits[platform]?.mode ?? saved.mode;
  const webhook = mode === "webhook" && typeof saved.webhook_path === "string" ? saved.webhook_path : undefined;
  return <div className="settings-im-grid">
    <div className="panel settings-platforms" role="group" aria-label="选择 IM 平台">
      {imChannels.map((channel) => {
        const meta = imPlatforms[channel];
        const state = channelState(channels?.find((status) => status.channel === channel)
          ?? { enabled: view.channels[channel].enabled, connected: false });
        return <Button key={channel} variant="ghost" className="settings-platform"
          aria-pressed={channel === platform} aria-controls="settings-platform-editor"
          aria-label={`${meta.label}，${state.label}`} onClick={() => onSelect(channel)}>
          <span className="icon-tile"><meta.icon size={16} aria-hidden="true" /></span>
          <span className="settings-platform-identity">
            <strong>{meta.label}</strong>
            <span className="settings-platform-state" data-state={state.id}><i aria-hidden="true" />{state.label}</span>
          </span>
        </Button>;
      })}
    </div>
    <section className="panel settings-panel settings-platform-editor" id="settings-platform-editor" aria-labelledby="settings-platform-title">
      <header className="settings-platform-header">
        <span className="icon-tile"><Icon size={19} aria-hidden="true" /></span>
        <div><h2 id="settings-platform-title">{label}</h2><p>{protocol}</p></div>
        <Field section={platform} field={enabledField} editor={editor} />
      </header>
      <Fields key={platform} section={platform} editor={editor} />
      {webhook && <WebhookAddress path={webhook} notify={notify} />}
      {platform === "discord" && <p className="settings-proxy-note"><Network size={15} aria-hidden="true" />
        <span>Discord 连接使用<a href="/proxy" target="_blank" rel="noopener noreferrer">网络代理<span className="sr-only">（在新标签页打开）</span></a>配置。</span>
      </p>}
      <div className="settings-access" role="group" aria-labelledby="settings-access-title" aria-describedby="settings-access-help">
        <div className="settings-access-heading">
          <h3 id="settings-access-title">访问权限</h3><p id="settings-access-help">多个 ID 用逗号分隔。</p>
        </div>
        <Fields section={platform} editor={editor} fields={accessFields} />
      </div>
    </section>
  </div>;
}

function SettingsReview({ changes, editor, discard }: {
  changes: SettingChange[]; editor: Editor; discard: () => void;
}) {
  const [confirm, setConfirm] = useState(false);
  return <Dialog.Root onOpenChange={() => setConfirm(false)}>
    <Dialog.Trigger asChild>
      <Button variant="outline" size="sm" disabled={editor.busy}>查看修改（{changes.length}）</Button>
    </Dialog.Trigger>
    <Dialog.Portal>
      <Dialog.Overlay className="proxy-dialog-overlay" />
      <Dialog.Content className="panel proxy-dialog settings-review" aria-describedby={undefined}>
        <Dialog.Title>{confirm ? "撤销所有未保存的修改？" : `待保存的修改（${changes.length}）`}</Dialog.Title>
        <ul>
          {changes.map(({ section, field, before, after }) => {
            const label = `${settingsSectionLabel(section)} · ${field.label}`;
            return <li key={fieldId(section, field.key)}>
              <div>
                <strong><span>{settingsSectionLabel(section)}</span>{field.label}</strong>
                <p>{before} <span aria-label="改为">→</span> <b>{after}</b></p>
              </div>
              {!confirm && <Button variant="ghost" size="sm" aria-label={`撤销 ${label}`} onClick={() => editor.change(section, field)}>
                <Undo2 size={15} />撤销
              </Button>}
            </li>;
          })}
        </ul>
        <div className="proxy-dialog-actions">
          {confirm ? <>
            <Button variant="outline" onClick={() => setConfirm(false)}>取消</Button>
            <Button onClick={discard}>确认撤销</Button>
          </> : <>
            <Button variant="ghost" onClick={() => setConfirm(true)}>全部撤销</Button>
            <Dialog.Close asChild><Button>继续编辑</Button></Dialog.Close>
          </>}
        </div>
      </Dialog.Content>
    </Dialog.Portal>
  </Dialog.Root>;
}

export function SettingsPage({ api, notify, channels, onUpdated, onDirtyChange }: {
  api: ConsoleApi; notify: Notify; channels?: ChannelStatus[]; onUpdated: (response: SettingsUpdateResponse) => void;
  onDirtyChange: (dirty: boolean) => void;
}) {
  const resource = useResource(api.getSettings);
  const view = resource.data;
  const [tab, setTab] = useState<Tab>("im");
  const [platform, setPlatform] = useState<ImChannel>("qq");
  const [edits, setEdits] = useState<SettingsEdits>({});
  const [operation, setOperation] = useState<Operation>();
  const [issue, setIssue] = useState<SettingIssue>();
  const [requestError, setRequestError] = useState("");
  const { patch, changes, issue: invalid } = view ? settingsPatch(view, edits) : { patch: {}, changes: [] };
  const dirty = changes.length > 0;
  const busy = resource.loading || !!operation;
  const resetScope: SettingsSection[] = tab === "im" ? [platform] : tab === "tools" ? ["acp", "update"] : [tab];
  const resetName = tab === "tools" ? "ACP 与更新" : sectionNames(resetScope);

  useLayoutEffect(() => {
    if (!dirty) return;
    onDirtyChange(true);
    function warn(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = true;
    }
    window.addEventListener("beforeunload", warn);
    return () => {
      onDirtyChange(false);
      window.removeEventListener("beforeunload", warn);
    };
  }, [dirty, onDirtyChange]);

  useEffect(() => {
    if (issue) document.getElementById(fieldId(issue.section, issue.key))?.focus();
  }, [issue]);

  function change(section: SettingsSection, field: SettingField, value?: SettingValue) {
    if (!view || busy) return;
    const base = field.kind === "secret" ? undefined : readSection(view, section)[field.key];
    const original = typeof base === "number" ? String(base) : base;
    setEdits((current) => {
      const next = { ...current };
      const delta = { ...next[section] };
      if (value === undefined || value === original) delete delta[field.key];
      else delta[field.key] = value;
      if (Object.keys(delta).length) next[section] = delta;
      else delete next[section];
      return next;
    });
    if (issue?.section === section && issue.key === field.key) setIssue(undefined);
    setRequestError("");
  }

  function showIssue(next: SettingIssue) {
    const { section } = next;
    if (isImChannel(section)) { setPlatform(section); setTab("im"); }
    else setTab(section === "acp" || section === "update" ? "tools" : section);
    setIssue(next);
  }

  function apply(response: SettingsUpdateResponse) {
    resource.update(() => response.settings);
    onUpdated(response);
  }

  function report(message: string, title: string) {
    setRequestError(message);
    notify({ title, description: message, status: "error" });
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!view || busy || !dirty) return;
    setRequestError("");
    if (invalid) { showIssue(invalid); return; }
    setIssue(undefined);
    setOperation("save");
    try {
      const response = await api.updateSettings(patch);
      if (!response.ok) throw new ApiError(0, "服务未确认保存，请重试。");
      apply(response);
      setEdits({});
      const reloaded = sectionNames(response.reloaded_sections);
      notify({ title: "系统设置已保存", description: reloaded ? `已热更新：${reloaded}` : undefined, status: "success" });
    } catch (failure) {
      const message = errorText(failure, "保存设置失败，请重试。");
      const match = /\b([a-z_]+)\.([a-z_]+)\b/.exec(message);
      if (match && isSettingsSection(match[1])) {
        const section = match[1];
        const field = settingField(section, match[2]);
        if (field && isSettingFieldVisible(field, readSection(view, section), edits[section])) {
          showIssue({ section, key: field.key, message });
          notify({ title: "保存设置失败", status: "error" });
          return;
        }
      }
      report(message, "保存设置失败");
    } finally {
      setOperation(undefined);
    }
  }

  async function reset() {
    if (busy || !view) return;
    setRequestError("");
    setOperation("reset");
    const done: SettingsSection[] = [];
    const reloaded: string[] = [];
    try {
      for (const section of resetScope) {
        const response = await api.resetSettings(section);
        if (!response.ok) throw new ApiError(0, "服务未确认恢复，请重试。");
        done.push(section);
        reloaded.push(...response.reloaded_sections);
        apply(response);
        setEdits((current) => {
          const next = { ...current };
          delete next[section];
          return next;
        });
        setIssue((current) => current?.section === section ? undefined : current);
      }
      notify({ title: `已恢复 ${resetName} 默认配置`, description: reloaded.length ? `已热更新：${sectionNames(reloaded)}` : undefined, status: "success" });
    } catch (failure) {
      const message = errorText(failure, "恢复默认失败，请重试。");
      report(done.length ? `已恢复 ${sectionNames(done)}；${settingsSectionLabel(resetScope[done.length])}：${message}` : message, "恢复默认失败");
    } finally {
      setOperation(undefined);
    }
  }

  const editor = view && { view, edits, busy, issue, change };
  const SaveIcon = operation === "save" ? LoaderCircle : Save;
  const ResetIcon = operation === "reset" ? LoaderCircle : RotateCcw;
  return <form className="page settings-page" noValidate onSubmit={(event) => void save(event)} aria-busy={!!operation}>
    <header className="page-heading settings-heading">
      <div className="settings-heading-copy">
        <h1>系统设置</h1>
        <p>管理 6 大 IM 平台、语音多模态、Muse 轮询、ACP 与 API 兼容。保存后立即生效。</p>
      </div>
      <div className="page-actions settings-actions" data-dirty={dirty}>
        <div className="settings-action-status" role="status">
          {view && <Badge tone={view.source === "runtime" ? "info" : "neutral"}>{view.source === "runtime" ? "运行期持久化" : "环境变量默认"}</Badge>}
          {dirty && editor && <SettingsReview changes={changes} editor={editor} discard={() => {
            setEdits({});
            setIssue(undefined);
            setRequestError("");
          }} />}
        </div>
        <div className="settings-action-buttons">
          <AlertDialog.Root>
            <AlertDialog.Trigger asChild>
              <Button variant="outline" size="sm" className="action-button" disabled={!view || busy} aria-busy={operation === "reset"}>
                <ResetIcon size={15} className={operation === "reset" ? "motion-safe:animate-spin" : ""} aria-hidden="true" />恢复当前页默认
              </Button>
            </AlertDialog.Trigger>
            <AlertDialog.Portal>
              <AlertDialog.Overlay className="proxy-dialog-overlay" />
              <AlertDialog.Content className="panel proxy-dialog">
                <AlertDialog.Title>恢复「{resetName}」默认配置？</AlertDialog.Title>
                <AlertDialog.Description>此处将立即恢复为环境变量默认值。{resetScope.some((section) => edits[section]) && "此处未保存的更改将丢弃。"}</AlertDialog.Description>
                <div className="proxy-dialog-actions">
                  <AlertDialog.Cancel asChild><Button variant="outline" className="action-button">取消</Button></AlertDialog.Cancel>
                  <AlertDialog.Action asChild><Button className="action-button" onClick={() => void reset()}>恢复默认</Button></AlertDialog.Action>
                </div>
              </AlertDialog.Content>
            </AlertDialog.Portal>
          </AlertDialog.Root>
          <Button type="submit" size="sm" className="action-button" disabled={!dirty || busy} aria-busy={operation === "save"}>
            <SaveIcon size={15} className={operation === "save" ? "motion-safe:animate-spin" : ""} aria-hidden="true" />保存并热生效
          </Button>
        </div>
      </div>
    </header>
    {!!resource.error && <Trouble retry={() => void resource.refresh()}>{errorText(resource.error, "读取系统设置失败。")}</Trouble>}
    {requestError && <Trouble>{requestError}</Trouble>}
    {!view && resource.loading && <Busy>正在读取系统设置</Busy>}
    {editor && <Tabs<Tab> value={tab} onValueChange={setTab} variant="segment" className="settings-tabs" labels={tabLabels}>
      <TabsList className="settings-tab-track" wrapperClassName="settings-tab-rail" aria-label="设置分类">
        {tabs.map(({ id, label, icon: Icon }) => <TabsTrigger key={id} value={id} className="settings-tab"
          icon={<Icon size={15} />}>{label}</TabsTrigger>)}
      </TabsList>
      <TabsContent value="im" className="settings-tab-panel">
        {tab === "im" && <PlatformEditor platform={platform} onSelect={setPlatform} channels={channels} editor={editor} notify={notify} />}
      </TabsContent>
      <TabsContent value="voice" className="settings-tab-panel">
        {tab === "voice" && <div className="settings-section-grid">
          <SettingsPanel id="settings-stt-title" title="语音识别 · STT" icon={Mic}><Fields section="voice" editor={editor} fields={sttFields} /></SettingsPanel>
          <TtsPanel api={api} editor={editor} />
        </div>}
      </TabsContent>
      <TabsContent value="muse" className="settings-tab-panel">
        {tab === "muse" && <SettingsPanel id="settings-muse-title" title="轮询与回复" icon={Timer}>
          <Fields section="muse" editor={editor} />
        </SettingsPanel>}
      </TabsContent>
      <TabsContent value="tools" className="settings-tab-panel">
        {tab === "tools" && <div className="settings-section-grid settings-tools-grid">
          <SettingsPanel id="settings-acp-title" title="ACP" icon={SquareTerminal}><Fields section="acp" editor={editor} /></SettingsPanel>
          <SettingsPanel id="settings-update-title" title="更新检查" icon={RadioTower}><Fields section="update" editor={editor} /></SettingsPanel>
        </div>}
      </TabsContent>
      <TabsContent value="api" className="settings-tab-panel">
        {tab === "api" && <ApiSettingsPanel editor={editor} notify={notify} />}
      </TabsContent>
    </Tabs>}
  </form>;
}
