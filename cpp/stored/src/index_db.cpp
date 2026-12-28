#include "oe/stored/index_db.hpp"

#include <sqlite3.h>
#include <unistd.h>

#include <stdexcept>

#include "oe/crypto.hpp"

namespace oe::store {

namespace {
constexpr const char* kSchema = R"SQL(
CREATE TABLE IF NOT EXISTS products (
  product_id        INTEGER PRIMARY KEY,
  acq_id            INTEGER NOT NULL,
  type              TEXT NOT NULL,
  level             TEXT NOT NULL,
  state             TEXT NOT NULL,
  retention_class   TEXT NOT NULL,
  priority_initial  REAL NOT NULL,
  priority_current  REAL NOT NULL,
  size              INTEGER NOT NULL,
  sha256            TEXT NOT NULL,
  start_ns          INTEGER NOT NULL,
  end_ns            INTEGER NOT NULL,
  time_base_version INTEGER NOT NULL,
  created_mt        INTEGER NOT NULL,
  boot_count        INTEGER NOT NULL,
  object            TEXT NOT NULL,
  manifest          TEXT NOT NULL,
  quality_flags     TEXT NOT NULL,
  parents           TEXT NOT NULL,
  pinned            INTEGER NOT NULL,
  drop_reason       TEXT NOT NULL,
  state_mt          INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS products_acq   ON products(acq_id);
CREATE INDEX IF NOT EXISTS products_type  ON products(type);
CREATE INDEX IF NOT EXISTS products_state ON products(state);
)SQL";

int64_t i64(uint64_t v) { return static_cast<int64_t>(v); }
uint64_t u64(sqlite3_stmt* s, int c) { return static_cast<uint64_t>(sqlite3_column_int64(s, c)); }
std::string txt(sqlite3_stmt* s, int c) {
  const auto* p = sqlite3_column_text(s, c);
  return p ? reinterpret_cast<const char*>(p) : "";
}

struct Stmt {
  sqlite3_stmt* s = nullptr;
  Stmt(sqlite3* db, const std::string& sql) {
    if (sqlite3_prepare_v2(db, sql.c_str(), -1, &s, nullptr) != SQLITE_OK) {
      throw std::runtime_error(std::string("sqlite prepare: ") + sqlite3_errmsg(db));
    }
  }
  ~Stmt() { sqlite3_finalize(s); }
};

ProductRow row_from(sqlite3_stmt* s) {
  ProductRow r;
  r.product_id = u64(s, 0);
  r.acq_id = u64(s, 1);
  r.type = txt(s, 2);
  r.level = txt(s, 3);
  r.state = txt(s, 4);
  r.retention_class = txt(s, 5);
  r.priority_initial = sqlite3_column_double(s, 6);
  r.priority_current = sqlite3_column_double(s, 7);
  r.size = u64(s, 8);
  r.sha256_hex = txt(s, 9);
  r.start_ns = u64(s, 10);
  r.end_ns = u64(s, 11);
  r.time_base_version = u64(s, 12);
  r.created_mt = u64(s, 13);
  r.boot_count = u64(s, 14);
  r.object = txt(s, 15);
  r.manifest = txt(s, 16);
  r.quality_flags_json = txt(s, 17);
  r.parents_json = txt(s, 18);
  r.pinned = sqlite3_column_int(s, 19) != 0;
  r.drop_reason = txt(s, 20);
  r.state_mt = u64(s, 21);
  return r;
}
constexpr const char* kCols =
    "product_id, acq_id, type, level, state, retention_class, priority_initial, "
    "priority_current, size, sha256, start_ns, end_ns, time_base_version, created_mt, "
    "boot_count, object, manifest, quality_flags, parents, pinned, drop_reason, state_mt";
}  // namespace

ProductRow ProductRow::from_manifest(const nlohmann::json& m, const nlohmann::json& commit) {
  ProductRow r;
  r.product_id = m.at("product_id").get<uint64_t>();
  r.acq_id = m.at("acq_id").get<uint64_t>();
  r.type = m.at("type").get<std::string>();
  r.level = m.at("level").get<std::string>();
  r.retention_class = m.at("retention_class").get<std::string>();
  r.priority_initial = m.at("priority_initial").get<double>();
  r.priority_current = r.priority_initial;
  r.size = m.at("size").get<uint64_t>();
  const auto& sha = m.at("sha256").get_binary();
  r.sha256_hex = to_hex(sha.data(), sha.size());
  r.start_ns = m.at("time").at("start_ns").get<uint64_t>();
  r.end_ns = m.at("time").at("end_ns").get<uint64_t>();
  r.time_base_version = m.at("time").at("time_base_version").get<uint64_t>();
  r.created_mt = m.at("created").at("mission_time_ns").get<uint64_t>();
  r.boot_count = m.at("created").at("boot_count").get<uint64_t>();
  r.object = commit.at("object").get<std::string>();
  r.manifest = commit.at("manifest").get<std::string>();
  r.quality_flags_json = m.at("quality_flags").dump();
  r.parents_json = m.at("parents").dump();
  return r;
}

nlohmann::json ProductRow::summary() const {
  return {{"product_id", product_id}, {"acq_id", acq_id}, {"type", type}, {"level", level},
          {"state", state}, {"retention_class", retention_class}, {"pinned", pinned},
          {"drop_reason", drop_reason}, {"state_mt", state_mt},
          {"priority", priority_current}, {"size", size}, {"sha256", sha256_hex},
          {"start_ns", start_ns}, {"end_ns", end_ns},
          {"quality_flags", nlohmann::json::parse(quality_flags_json)},
          {"parents", nlohmann::json::parse(parents_json)}};
}

IndexDb::IndexDb(std::string path) : path_(std::move(path)) {}
IndexDb::~IndexDb() {
  if (db_) sqlite3_close(db_);
}

void IndexDb::exec(const char* sql) {
  char* err = nullptr;
  if (sqlite3_exec(db_, sql, nullptr, nullptr, &err) != SQLITE_OK) {
    std::string e = err ? err : "?";
    sqlite3_free(err);
    throw std::runtime_error("sqlite: " + e + " in: " + std::string(sql).substr(0, 60));
  }
}

void IndexDb::open() {
  if (sqlite3_open(path_.c_str(), &db_) != SQLITE_OK) {
    throw std::runtime_error("sqlite open " + path_ + ": " + sqlite3_errmsg(db_));
  }
  sqlite3_busy_timeout(db_, 5000);
  exec("PRAGMA journal_mode=WAL;");
  exec("PRAGMA synchronous=FULL;");
  exec(kSchema);
}

int IndexDb::schema_version() {
  Stmt st(db_, "PRAGMA user_version;");
  return sqlite3_step(st.s) == SQLITE_ROW ? sqlite3_column_int(st.s, 0) : 0;
}

bool IndexDb::integrity_ok() {
  try {
    Stmt st(db_, "PRAGMA integrity_check;");
    return sqlite3_step(st.s) == SQLITE_ROW && txt(st.s, 0) == "ok";
  } catch (const std::exception&) {
    return false;
  }
}

void IndexDb::recreate() {
  if (db_) sqlite3_close(db_);
  db_ = nullptr;
  for (const char* sfx : {"", "-wal", "-shm"}) ::unlink((path_ + sfx).c_str());
  open();
  exec(("PRAGMA user_version=" + std::to_string(kSchemaVersion) + ";").c_str());
}

void IndexDb::begin() { exec("BEGIN IMMEDIATE;"); }
void IndexDb::commit_txn() { exec("COMMIT;"); }
void IndexDb::rollback() { exec("ROLLBACK;"); }

void IndexDb::upsert(const ProductRow& r) {
  Stmt st(db_, std::string("INSERT OR REPLACE INTO products (") + kCols +
                   ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)");
  int i = 1;
  sqlite3_bind_int64(st.s, i++, i64(r.product_id));
  sqlite3_bind_int64(st.s, i++, i64(r.acq_id));
  sqlite3_bind_text(st.s, i++, r.type.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_text(st.s, i++, r.level.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_text(st.s, i++, r.state.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_text(st.s, i++, r.retention_class.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_double(st.s, i++, r.priority_initial);
  sqlite3_bind_double(st.s, i++, r.priority_current);
  sqlite3_bind_int64(st.s, i++, i64(r.size));
  sqlite3_bind_text(st.s, i++, r.sha256_hex.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_int64(st.s, i++, i64(r.start_ns));
  sqlite3_bind_int64(st.s, i++, i64(r.end_ns));
  sqlite3_bind_int64(st.s, i++, i64(r.time_base_version));
  sqlite3_bind_int64(st.s, i++, i64(r.created_mt));
  sqlite3_bind_int64(st.s, i++, i64(r.boot_count));
  sqlite3_bind_text(st.s, i++, r.object.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_text(st.s, i++, r.manifest.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_text(st.s, i++, r.quality_flags_json.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_text(st.s, i++, r.parents_json.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_int(st.s, i++, r.pinned ? 1 : 0);
  sqlite3_bind_text(st.s, i++, r.drop_reason.c_str(), -1, SQLITE_TRANSIENT);
  sqlite3_bind_int64(st.s, i++, i64(r.state_mt));
  if (sqlite3_step(st.s) != SQLITE_DONE) {
    throw std::runtime_error(std::string("sqlite upsert: ") + sqlite3_errmsg(db_));
  }
}

void IndexDb::remove(uint64_t product_id) {
  Stmt st(db_, "DELETE FROM products WHERE product_id = ?");
  sqlite3_bind_int64(st.s, 1, i64(product_id));
  sqlite3_step(st.s);
}

std::set<uint64_t> IndexDb::all_ids() {
  std::set<uint64_t> out;
  Stmt st(db_, "SELECT product_id FROM products");
  while (sqlite3_step(st.s) == SQLITE_ROW) out.insert(u64(st.s, 0));
  return out;
}

std::optional<ProductRow> IndexDb::get(uint64_t product_id) {
  Stmt st(db_, std::string("SELECT ") + kCols + " FROM products WHERE product_id = ?");
  sqlite3_bind_int64(st.s, 1, i64(product_id));
  if (sqlite3_step(st.s) == SQLITE_ROW) return row_from(st.s);
  return std::nullopt;
}

std::vector<ProductRow> IndexDb::query(const QueryFilter& f) {
  std::string sql = std::string("SELECT ") + kCols + " FROM products WHERE 1=1";
  if (f.acq_id) sql += " AND acq_id = ?";
  if (f.type) sql += " AND type = ?";
  if (f.level) sql += " AND level = ?";
  if (f.state) sql += " AND state = ?";
  if (f.t_from) sql += " AND end_ns >= ?";
  if (f.t_to) sql += " AND start_ns <= ?";
  sql += " ORDER BY product_id LIMIT ?";
  Stmt st(db_, sql);
  int i = 1;
  if (f.acq_id) sqlite3_bind_int64(st.s, i++, i64(*f.acq_id));
  if (f.type) sqlite3_bind_text(st.s, i++, f.type->c_str(), -1, SQLITE_TRANSIENT);
  if (f.level) sqlite3_bind_text(st.s, i++, f.level->c_str(), -1, SQLITE_TRANSIENT);
  if (f.state) sqlite3_bind_text(st.s, i++, f.state->c_str(), -1, SQLITE_TRANSIENT);
  if (f.t_from) sqlite3_bind_int64(st.s, i++, i64(*f.t_from));
  if (f.t_to) sqlite3_bind_int64(st.s, i++, i64(*f.t_to));
  sqlite3_bind_int64(st.s, i++, i64(f.limit));
  std::vector<ProductRow> out;
  while (sqlite3_step(st.s) == SQLITE_ROW) out.push_back(row_from(st.s));
  return out;
}

std::vector<std::pair<std::string, uint64_t>> IndexDb::bytes_by_class() {
  std::vector<std::pair<std::string, uint64_t>> out;
  Stmt st(db_, "SELECT retention_class, SUM(size) FROM products WHERE state != 'DELETED' "
               "GROUP BY retention_class ORDER BY retention_class");
  while (sqlite3_step(st.s) == SQLITE_ROW) out.emplace_back(txt(st.s, 0), u64(st.s, 1));
  return out;
}

}  // namespace oe::store
