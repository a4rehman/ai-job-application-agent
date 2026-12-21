import React, { useCallback, useEffect, useState } from 'react';
import { api } from '../services/api';
import {
  CheckCircle2,
  Circle,
  ArrowRight,
  X,
  Rocket,
  PartyPopper,
  ChevronRight,
} from 'lucide-react';

const hiddenKey = (userId) => `onboarding:hidden:${userId}`;

/**
 * Loads the signed-in user's getting-started progress and keeps it fresh:
 * it re-checks after any change the user makes (api.js fires
 * "onboarding:refresh"), when the tab changes, and when the window regains focus.
 */
export function useOnboarding(userId, currentTab) {
  const [status, setStatus] = useState(null);
  const [hidden, setHiddenState] = useState(
    () => !!userId && localStorage.getItem(hiddenKey(userId)) === '1'
  );

  const refresh = useCallback(async () => {
    if (!userId) {
      setStatus(null);
      return;
    }
    try {
      setStatus(await api.getOnboardingStatus());
    } catch {
      // The guide is optional; never block the app if it can't load.
    }
  }, [userId]);

  useEffect(() => {
    setHiddenState(!!userId && localStorage.getItem(hiddenKey(userId)) === '1');
  }, [userId]);

  useEffect(() => {
    refresh();
  }, [refresh, currentTab]);

  useEffect(() => {
    let timer;
    // Debounced: a save can fire several requests in a row.
    const onChange = () => {
      clearTimeout(timer);
      timer = setTimeout(refresh, 600);
    };
    window.addEventListener('onboarding:refresh', onChange);
    window.addEventListener('focus', onChange);
    return () => {
      clearTimeout(timer);
      window.removeEventListener('onboarding:refresh', onChange);
      window.removeEventListener('focus', onChange);
    };
  }, [refresh]);

  const setHidden = (value) => {
    if (userId) localStorage.setItem(hiddenKey(userId), value ? '1' : '0');
    setHiddenState(value);
  };

  return { status, hidden, setHidden, refresh };
}

/** Full checklist card, shown at the top of the dashboard. */
export function OnboardingChecklist({ status, onGo, onHide }) {
  if (!status) return null;
  const { steps, completed, total, next_step: nextId, is_complete: isComplete } = status;
  const pct = Math.round((completed / total) * 100);

  return (
    <section
      aria-label="Getting started guide"
      className="rounded-2xl border border-emerald-500/30 bg-gradient-to-br from-emerald-950/40 via-slate-900 to-slate-900 p-6"
    >
      <div className="flex items-start justify-between gap-4">
        <div>
          <h2 className="text-lg font-bold text-white flex items-center gap-2">
            {isComplete ? (
              <PartyPopper className="w-5 h-5 text-emerald-400" />
            ) : (
              <Rocket className="w-5 h-5 text-emerald-400" />
            )}
            <span>{isComplete ? 'You are all set!' : 'Getting started'}</span>
          </h2>
          <p className="text-sm text-slate-400 mt-1">
            {isComplete
              ? 'Mubarak ho! Aap ne saare steps mukammal kar liye. Ab naye matches ke liye Dashboard dekhte rahein.'
              : 'Follow these steps one by one. Har step ke baad agla step yahan khud highlight ho jayega.'}
          </p>
        </div>
        <button
          onClick={onHide}
          className="p-1.5 rounded-lg text-slate-500 hover:text-slate-200 hover:bg-slate-800"
          title="Hide guide (you can open it again from the sidebar)"
          aria-label="Hide guide"
        >
          <X className="w-4 h-4" />
        </button>
      </div>

      <div className="mt-4 flex items-center gap-3">
        <div className="flex-1 h-2 rounded-full bg-slate-800 overflow-hidden">
          <div
            className="h-full bg-emerald-500 transition-all duration-500"
            style={{ width: `${pct}%` }}
          />
        </div>
        <span className="text-xs font-semibold text-slate-300 shrink-0">
          {completed} of {total} done
        </span>
      </div>

      <ol className="mt-5 space-y-2">
        {steps.map((step, i) => {
          const isNext = step.id === nextId;
          return (
            <li
              key={step.id}
              className={`flex items-start gap-3 rounded-xl p-3 border transition-colors ${
                isNext
                  ? 'border-emerald-500/40 bg-emerald-500/10'
                  : 'border-transparent'
              }`}
            >
              <div className="mt-0.5 shrink-0">
                {step.done ? (
                  <CheckCircle2 className="w-5 h-5 text-emerald-400" />
                ) : (
                  <Circle className={`w-5 h-5 ${isNext ? 'text-emerald-300' : 'text-slate-600'}`} />
                )}
              </div>
              <div className="flex-1 min-w-0">
                <p
                  className={`text-sm font-semibold ${
                    step.done ? 'text-slate-500 line-through' : 'text-slate-100'
                  }`}
                >
                  <span className="text-slate-500 font-normal mr-1.5">Step {i + 1}.</span>
                  {step.title}
                </p>
                {!step.done && (
                  <p className="text-xs text-slate-400 mt-0.5">{step.hint}</p>
                )}
              </div>
              {isNext && (
                <button
                  onClick={() => onGo(step.tab)}
                  className="shrink-0 px-3 py-1.5 bg-emerald-500 hover:bg-emerald-600 text-white font-medium text-xs rounded-lg flex items-center gap-1.5"
                >
                  <span>{step.action}</span>
                  <ArrowRight className="w-3.5 h-3.5" />
                </button>
              )}
            </li>
          );
        })}
      </ol>
    </section>
  );
}

/** One-line "what to do next" bar, shown under the header on other pages. */
export function NextStepBar({ status, currentTab, onGo, onHide }) {
  if (!status || status.is_complete) return null;
  const index = status.steps.findIndex((s) => s.id === status.next_step);
  const step = status.steps[index];
  if (!step) return null;
  const onThisPage = step.tab === currentTab;

  return (
    <div className="mx-8 mt-6 flex items-center gap-3 rounded-xl border border-emerald-500/30 bg-emerald-500/10 px-4 py-3 text-sm">
      <Rocket className="w-4 h-4 text-emerald-400 shrink-0" />
      <div className="flex-1 min-w-0">
        <p className="text-slate-100">
          <span className="font-semibold text-emerald-300">
            Next step ({index + 1} of {status.total}):
          </span>{' '}
          {step.title}
        </p>
        <p className="text-xs text-slate-400 mt-0.5">
          {onThisPage ? `Yahi page hai. ${step.hint}` : step.hint}
        </p>
      </div>
      {!onThisPage && (
        <button
          onClick={() => onGo(step.tab)}
          className="shrink-0 px-3 py-1.5 bg-emerald-500 hover:bg-emerald-600 text-white font-medium text-xs rounded-lg flex items-center gap-1"
        >
          <span>{step.action}</span>
          <ChevronRight className="w-3.5 h-3.5" />
        </button>
      )}
      <button
        onClick={onHide}
        className="p-1 rounded text-slate-500 hover:text-slate-200"
        title="Hide guide (you can open it again from the sidebar)"
        aria-label="Hide guide"
      >
        <X className="w-4 h-4" />
      </button>
    </div>
  );
}
