/** What the API sends, as far as the dashboard reads it. Money and quantities that the API sends as numbers stay numbers here. */
export type Role = "owner" | "manager" | "staff";

export interface Organisation {
  tenant_id: string;
  name: string;
  role: Role;
}

export interface Me {
  user_id: string;
  email: string | null;
  email_verified: boolean;
  name: string | null;
  organisations: Organisation[];
}

export interface Store {
  id: string;
  name: string;
  timezone: string;
  currency: string;
}

export interface AnalysisRun {
  id: string;
  as_of: string;
  now_hour: number;
  now_minute: number;
  sku_count: number;
  created_at: string;
  summary: Record<string, number>;
  quality: { score: number; open_issues: number; missing_cost_items: number; duplicate_barcodes: number; impossible_counts: number };
  tables: Record<string, number>;
}

export interface StockItem {
  sku: string;
  item_name: string;
  category: string;
  barcode: string | null;
  status: "Healthy" | "Understock" | "Overstock" | string;
  critical: boolean;
  current_units: number;
  days_cover: number | null;
  daily_units: number;
  pending_units: number;
  next_delivery_day: string | null;
}

export interface StockPage {
  run: { id: string; as_of: string };
  total: number;
  limit: number;
  offset: number;
  items: StockItem[];
}

export interface Recommendation {
  id: string;
  kind: string;
  title: string;
  detail: string;
  priority: number;
}

export interface RecommendationPage {
  run: { id: string; as_of: string };
  total: number;
  items: Recommendation[];
}
