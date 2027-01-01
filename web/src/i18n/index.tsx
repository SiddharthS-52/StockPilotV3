import { createContext, useContext, useEffect, useMemo, type ReactNode } from "react";
import { formatDateTime, formatDay, formatMoney, formatNumber, LOCALE, translate, type MessageKey, type Vars } from "./core";

export interface I18n {
  t: (key: MessageKey, vars?: Vars) => string;
  number: typeof formatNumber;
  money: typeof formatMoney;
  day: typeof formatDay;
  dateTime: typeof formatDateTime;
}

const value: I18n = { t: (key, vars) => translate(key, vars), number: formatNumber, money: formatMoney, day: formatDay, dateTime: formatDateTime };
const Context = createContext<I18n>(value);

export function I18nProvider({ children }: { children: ReactNode }) {
  useEffect(() => {
    document.documentElement.lang = LOCALE.split("-")[0] ?? "en";
  }, []);
  const memo = useMemo(() => value, []);
  return <Context.Provider value={memo}>{children}</Context.Provider>;
}

export function useI18n(): I18n {
  return useContext(Context);
}

export type { MessageKey };
