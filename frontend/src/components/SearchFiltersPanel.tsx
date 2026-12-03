import { useState, type FormEvent, type KeyboardEvent } from 'react';
import type { EmailScope } from '../types';

// Mirrors the server's metadata-key check (services/search.py); anything else
// would come back as a 400, so say so before the user hits Apply.
const VALID_FIELD = /^[A-Za-z0-9_ ]+$/;

interface Props {
  id: string;
  emailAddress: string;
  onEmailAddressChange: (v: string) => void;
  emailScope: EmailScope;
  onEmailScopeChange: (v: EmailScope) => void;
  dateFrom: string;
  onDateFromChange: (v: string) => void;
  dateTo: string;
  onDateToChange: (v: string) => void;
  metadataFilters: Record<string, string>;
  onMetadataFiltersChange: (v: Record<string, string>) => void;
  /** Known metadata field names for the current production (may be empty). */
  metadataKeys: string[];
  /** Run the search. `metadata` includes a field/value the user typed but never added. */
  onApply: (metadata: Record<string, string>) => void;
  onClearAll: () => void;
}

/**
 * The omnibox's Filters popover: date range, email address, and metadata
 * field filters in labelled sections, with one Apply/Clear footer. State
 * lives in Omnibox (the filter count on its button needs it); only the
 * not-yet-added metadata row is local.
 */
export default function SearchFiltersPanel({
  id, emailAddress, onEmailAddressChange, emailScope, onEmailScopeChange,
  dateFrom, onDateFromChange, dateTo, onDateToChange,
  metadataFilters, onMetadataFiltersChange, metadataKeys, onApply, onClearAll,
}: Props) {
  const [fieldName, setFieldName] = useState('');
  const [fieldValue, setFieldValue] = useState('');
  const [fieldError, setFieldError] = useState<string | null>(null);
  // Keys the server would reject can't be filtered on, so don't suggest them.
  const suggestions = metadataKeys.filter(k => VALID_FIELD.test(k));

  const dateActive = !!(dateFrom || dateTo);
  const emailActive = emailAddress.trim().length > 0;
  const chips = Object.entries(metadataFilters);
  const dateInverted = !!(dateFrom && dateTo && dateFrom > dateTo);
  const anyActive = dateActive || emailActive || chips.length > 0 || !!fieldName || !!fieldValue;

  /** Validate the pending field/value row. Returns the pair, null if empty, or false if invalid. */
  const pending = (): [string, string] | null | false => {
    const k = fieldName.trim();
    const v = fieldValue.trim();
    if (!k && !v) return null;
    if (!k) { setFieldError('Choose a field for this value.'); return false; }
    if (!v) { setFieldError(`Enter a value for ${k}.`); return false; }
    if (!VALID_FIELD.test(k)) {
      setFieldError('Field names can use letters, numbers, spaces and underscores only.');
      return false;
    }
    return [k, v];
  };

  const addPending = () => {
    const p = pending();
    if (!p) return;
    onMetadataFiltersChange({ ...metadataFilters, [p[0]]: p[1] });
    setFieldName('');
    setFieldValue('');
    setFieldError(null);
  };

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const p = pending();
    if (p === false) return;
    let metadata = metadataFilters;
    if (p) {
      metadata = { ...metadataFilters, [p[0]]: p[1] };
      onMetadataFiltersChange(metadata);
      setFieldName('');
      setFieldValue('');
      setFieldError(null);
    }
    onApply(metadata);
  };

  // Enter in the metadata row adds the filter rather than running the search.
  // With the row empty, Enter falls through and applies the filters.
  const addOnEnter = (e: KeyboardEvent<HTMLInputElement>) => {
    if (e.key !== 'Enter' || (!fieldName.trim() && !fieldValue.trim())) return;
    e.preventDefault();
    addPending();
  };

  const removeChip = (k: string) => {
    const next = { ...metadataFilters };
    delete next[k];
    onMetadataFiltersChange(next);
  };

  const clearAll = () => {
    setFieldName('');
    setFieldValue('');
    setFieldError(null);
    onClearAll();
  };

  return (
    <form id={id} className="dropdown omnibox-menu sf-panel" onSubmit={submit} aria-label="Search filters">
      <div className="sf-body">
        <section className="sf-section" aria-labelledby={`${id}-date-title`}>
          <div className="sf-head">
            <h3 className="sf-title" id={`${id}-date-title`}>Date</h3>
            {dateActive && (
              <button type="button" className="sf-clear"
                onClick={() => { onDateFromChange(''); onDateToChange(''); }}>
                Clear dates
              </button>
            )}
          </div>
          <p className="sf-hint" id={`${id}-date-hint`}>
            Uses the sent date for emails and the created date for other files. Both days are included.
          </p>
          <div className="sf-date-grid">
            <div>
              <label className="input-label" htmlFor={`${id}-from`}>From</label>
              <input id={`${id}-from`} type="date" className="input input-sm"
                value={dateFrom} max={dateTo || undefined}
                aria-describedby={`${id}-date-hint`} aria-invalid={dateInverted || undefined}
                onChange={e => onDateFromChange(e.target.value)} />
            </div>
            <div>
              <label className="input-label" htmlFor={`${id}-to`}>To</label>
              <input id={`${id}-to`} type="date" className="input input-sm"
                value={dateTo} min={dateFrom || undefined}
                aria-describedby={`${id}-date-hint`} aria-invalid={dateInverted || undefined}
                onChange={e => onDateToChange(e.target.value)} />
            </div>
          </div>
          <p className="sf-note">Leave one side empty for “on or after” or “on or before”.</p>
          {dateInverted && <p className="sf-error" role="alert">The From date is after the To date.</p>}
        </section>

        <section className="sf-section" aria-labelledby={`${id}-email-title`}>
          <div className="sf-head">
            <h3 className="sf-title" id={`${id}-email-title`}>Email address</h3>
            {emailActive && (
              <button type="button" className="sf-clear" onClick={() => onEmailAddressChange('')}>
                Clear
              </button>
            )}
          </div>
          <label className="visually-hidden" htmlFor={`${id}-email`}>Email address or domain</label>
          <input id={`${id}-email`} type="text" className="input input-sm"
            placeholder="jane@example.com or @example.com"
            autoComplete="off" spellCheck={false}
            value={emailAddress} onChange={e => onEmailAddressChange(e.target.value)} />
          <div className="sf-scope" role="radiogroup" aria-label="Match the address as">
            {([
              ['from', 'Sender'],
              ['any', 'Any participant'],
            ] as const).map(([value, label]) => (
              <label key={value} className="sf-seg">
                <input type="radio" name={`${id}-scope`} value={value}
                  checked={emailScope === value} onChange={() => onEmailScopeChange(value)} />
                <span>{label}</span>
              </label>
            ))}
          </div>
          <p className="sf-note">
            {emailScope === 'from'
              ? 'Only emails sent from this address.'
              : 'Emails where this address is in From, To, Cc or Bcc.'}
          </p>
        </section>

        <section className="sf-section" aria-labelledby={`${id}-meta-title`}>
          <div className="sf-head">
            <h3 className="sf-title" id={`${id}-meta-title`}>Metadata</h3>
            {chips.length > 0 && (
              <button type="button" className="sf-clear" onClick={() => onMetadataFiltersChange({})}>
                Clear
              </button>
            )}
          </div>
          <p className="sf-hint">
            Match a field from the load file, such as Custodian or Doc Type. A document matches when the field contains the value.
          </p>
          {chips.length > 0 && (
            <ul className="sf-chips" aria-label="Metadata filters">
              {chips.map(([k, v]) => (
                <li key={k} className="sf-chip">
                  <span className="sf-chip-key">{k}</span>
                  <span className="sf-chip-val">{v}</span>
                  <button type="button" className="sf-chip-x" aria-label={`Remove ${k} filter`}
                    onClick={() => removeChip(k)}>×</button>
                </li>
              ))}
            </ul>
          )}
          <div className="sf-meta-row">
            <div className="sf-meta-field">
              <label className="input-label" htmlFor={`${id}-field`}>Field</label>
              <input id={`${id}-field`} type="text" className="input input-sm"
                list={suggestions.length > 0 ? `${id}-fields` : undefined}
                placeholder={suggestions.length > 0 ? 'Pick or type a field' : 'e.g. Custodian'}
                autoComplete="off" spellCheck={false}
                value={fieldName}
                aria-invalid={fieldError ? true : undefined}
                aria-describedby={fieldError ? `${id}-field-error` : undefined}
                onChange={e => { setFieldName(e.target.value); setFieldError(null); }}
                onKeyDown={addOnEnter} />
              {suggestions.length > 0 && (
                <datalist id={`${id}-fields`}>
                  {suggestions.map(k => <option key={k} value={k} />)}
                </datalist>
              )}
            </div>
            <div className="sf-meta-value">
              <label className="input-label" htmlFor={`${id}-value`}>Contains</label>
              <input id={`${id}-value`} type="text" className="input input-sm"
                placeholder="e.g. Smith"
                autoComplete="off"
                value={fieldValue}
                onChange={e => { setFieldValue(e.target.value); setFieldError(null); }}
                onKeyDown={addOnEnter} />
            </div>
            <button type="button" className="btn btn-secondary btn-sm sf-meta-add" onClick={addPending}>
              Add
            </button>
          </div>
          {fieldError && <p className="sf-error" id={`${id}-field-error`} role="alert">{fieldError}</p>}
        </section>
      </div>

      <div className="sf-footer">
        <button type="button" className="btn btn-ghost btn-sm" onClick={clearAll} disabled={!anyActive}>
          Clear all
        </button>
        <button type="submit" className="btn btn-primary btn-sm">Apply filters</button>
      </div>
    </form>
  );
}
