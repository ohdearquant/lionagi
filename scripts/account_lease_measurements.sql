-- Run with sqlite3 -readonly. Bind @as_of (UTC instant) and @month (credit
-- period) to repeat a snapshot. Unbound parameters mean now and all periods.
WITH elapsed(population, ms) AS (
    SELECT CASE state WHEN 'open' THEN 'open' ELSE 'complete' END,
           round((julianday(CASE state WHEN 'open' THEN coalesce(@as_of, 'now')
                                       ELSE settled_at END) - julianday(created_at)) * 86400000)
    FROM attempt
    WHERE provider = 'anthropic' AND (@month IS NULL OR month_utc = @month)
      AND (state = 'open' OR (state = 'settled' AND outcome = 'complete'))
), samples AS (
    SELECT population, CASE WHEN ms >= 0 THEN ms END AS ms FROM elapsed
), ranked AS (
    SELECT population, ms,
           row_number() OVER (PARTITION BY population ORDER BY ms IS NULL, ms) AS rank,
           count(ms) OVER (PARTITION BY population) AS n
    FROM samples
), populations(name) AS (VALUES ('complete'), ('open'))
SELECT name AS population, count(ms) AS measured,
       count(population) - count(ms) AS invalid_times,
       min(ms) / 1000.0 AS min_s,
       max(CASE WHEN rank = (999 * n + 999) / 1000 THEN ms END) / 1000.0 AS p999_s,
       max(ms) / 1000.0 AS max_s,
       CASE WHEN name = 'open' THEN count(CASE WHEN ms > 7200000 THEN 1 END) END AS over_2h
FROM populations LEFT JOIN ranked ON name = population
GROUP BY name ORDER BY name;
