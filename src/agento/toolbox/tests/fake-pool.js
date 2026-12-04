// A pool double for a registry build, which reads on one borrowed connection inside one snapshot
// (config-loader.js withConsistentSnapshot). The connection answers with the pool's own query; the
// transaction statements reach no sequenced mock.
const TRANSACTION = /^(SET TRANSACTION|START TRANSACTION|ROLLBACK)/;

export function withConnection(pool) {
  const query = (sql, params) => (TRANSACTION.test(sql) ? Promise.resolve([[]]) : pool.query(sql, params));
  return { ...pool, getConnection: async () => ({ query, release() {}, destroy() {} }) };
}
