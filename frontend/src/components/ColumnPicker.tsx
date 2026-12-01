import { DOC_COLUMNS, type useDocColumns } from '../hooks/useDocColumns';

export default function ColumnPicker({ show, toggle, reset }: ReturnType<typeof useDocColumns>) {
  return (
    <details className="column-picker">
      <summary className="btn btn-ghost btn-sm" title="Choose which columns to show">Columns</summary>
      <div className="column-picker-menu card" role="group" aria-label="Visible columns">
        {DOC_COLUMNS.map(c => {
          const locked = 'locked' in c && c.locked;
          return (
            <label key={c.key} className="column-picker-item">
              <input
                type="checkbox"
                checked={locked || show(c.key)}
                disabled={locked}
                onChange={() => toggle(c.key)}
              />
              {c.label}
            </label>
          );
        })}
        <button type="button" className="btn btn-ghost btn-xs column-picker-reset" onClick={reset}>
          Reset to default
        </button>
      </div>
    </details>
  );
}
