import {useEffect, useRef, useState} from 'react';
import {api} from './api';

type Contact = {account: string; chat_name: string};
type ContactDraft = Contact & {key: number};

type QQSettings = {
  enabled: boolean;
  accounts: string[];
  contacts?: Contact[];
  service: {state: string; reason?: string | null; last_reason?: string | null};
};

const states: Record<string, string> = {
  disabled: '已关闭', starting: '正在加载设置', idle: '等待 QQ 消息',
  handled: '已处理消息', blocked: '等待核验', unavailable: '服务不可用',
};
const reasons: Record<string, string> = {
  sender_account_evidence_missing: '当前 QQ 窗口无法核验发送者 QQ 账号',
  sender_account_unverified: '当前 QQ 窗口无法核验发送者 QQ 账号',
  account_not_authorized: '发送者不在白名单中',
  chat_name_mismatch: '私聊显示名与白名单不一致',
  chat_name_unverified: '未确认当前私聊显示名',
  message_identity_missing: 'QQ 窗口没有提供稳定的消息 ID',
  authorized_chat_names_required: '白名单还需要填写聊天名称',
  qq_window_not_visible: '未找到 QQ 主窗口',
  conversation_not_located: '等待定位 QQ 私聊',
  resume_timeout: '控制器未能恢复',
  no_pending_signal: '',
};

export function QQReplySettings() {
  const [settings, setSettings] = useState<QQSettings | null>(null);
  const [draft, setDraft] = useState<ContactDraft[] | null>(null);
  const nextKey = useRef(0);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState('');
  const [connectionError, setConnectionError] = useState('');

  useEffect(() => {
    let mounted = true;
    let timer: ReturnType<typeof setTimeout>;
    async function refresh() {
      try {
        const value = await api('qq/reply-settings') as QQSettings;
        if (mounted) {
          setSettings(value);
          setDraft(current => current ?? (value.contacts ?? value.accounts.map(account => ({
            account, chat_name: '',
          }))).map(contact => ({...contact, key: nextKey.current++})));
          setConnectionError('');
        }
      } catch (error) {
        if (mounted) setConnectionError(String(error));
      } finally {
        if (mounted) timer = setTimeout(refresh, 3000);
      }
    }
    void refresh();
    return () => { mounted = false; clearTimeout(timer); };
  }, []);

  async function save(enabled: boolean, keepWhitelist = false) {
    setSaving(true);
    setNotice('');
    try {
      const contacts = (draft ?? []).map(({account, chat_name}) => ({account, chat_name}));
      const next = await api('qq/reply-settings', keepWhitelist ? {enabled} : {enabled, contacts}) as QQSettings;
      setSettings(next);
      if (!keepWhitelist) setDraft((next.contacts ?? contacts)
        .map(contact => ({...contact, key: nextKey.current++})));
      setNotice('设置已保存。');
    } catch (error) {
      setNotice(String(error));
    } finally {
      setSaving(false);
    }
  }

  const service = settings?.service;
  const reason = service?.reason === 'no_pending_signal' ? service.last_reason : service?.reason;
  const detail = reason ? reasons[reason] ?? reason : '';
  const editable = Boolean(settings) && !saving;
  const complete = (draft ?? []).every(row => /^[0-9]{4,20}$/.test(row.account.trim()) && row.chat_name.trim());
  function update(key: number, field: keyof Contact, value: string) {
    setDraft(current => current?.map(row => row.key === key ? {...row, [field]: value} : row) ?? []);
  }
  function addContact() {
    const entry = {key: nextKey.current++, account: '', chat_name: ''};
    setDraft(current => [...(current ?? []), entry]);
  }
  return <section className="setting-section">
    <h3>QQ 自动回复</h3>
    <p role="status">服务状态　{connectionError ? '无法读取' : service ? states[service.state] ?? service.state : '正在读取'}{detail && ` · ${detail}`}</p>
    <p>QQ 号填对方资料卡上的号码，聊天名称填当前私聊标题。两项一致后才允许回复。</p>
    <form onSubmit={event => { event.preventDefault(); if (settings) void save(settings.enabled); }}>
      <fieldset className="qq-reply-whitelist" disabled={!editable}>
        <legend>自动回复用户白名单</legend>
        {(draft ?? []).map((row, index) => <fieldset className="qq-reply-contact" key={row.key}>
          <legend>{row.chat_name.trim() || `联系人 ${index + 1}`}</legend>
          <label className="library-field">QQ 号
            <input inputMode="numeric" pattern="[0-9]{4,20}" maxLength={20} required value={row.account}
              onChange={event => update(row.key, 'account', event.target.value)} />
          </label>
          <label className="library-field">聊天名称
            <input maxLength={100} required value={row.chat_name}
              onChange={event => update(row.key, 'chat_name', event.target.value)} />
          </label>
          <button type="button" aria-label={`移除联系人 ${index + 1}`}
            onClick={() => setDraft(current => current?.filter(item => item.key !== row.key) ?? [])}>移除条目</button>
        </fieldset>)}
        <button type="button" disabled={(draft?.length ?? 0) >= 100} onClick={addContact}>
          添加条目
        </button>
      </fieldset>
      <button type="submit" disabled={!editable || !complete}>保存白名单</button>{' '}
      <button type="button" disabled={!editable || settings?.enabled || !draft?.length || !complete} onClick={() => void save(true)}>开启自动回复</button>{' '}
      <button type="button" disabled={!settings || saving || !settings.enabled} onClick={() => void save(false, true)}>关闭自动回复</button>
    </form>
    {(notice || connectionError) && <p role="status">{notice || connectionError}</p>}
  </section>;
}
