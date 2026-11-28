-- PostgreSQL versions of DuckDB functions used by the DAComp-DE pipelines (held-out port, declared in the paper).
-- Created in every warehouse database; behaviour follows the DuckDB documentation for the common arguments.
CREATE OR REPLACE FUNCTION public.fl_fmt(fmt text) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE f text := fmt;
BEGIN
  f := replace(f, '%Y', 'YYYY'); f := replace(f, '%y', 'YY'); f := replace(f, '%m', 'MM'); f := replace(f, '%d', 'DD');
  f := replace(f, '%H', 'HH24'); f := replace(f, '%I', 'HH12'); f := replace(f, '%M', 'MI'); f := replace(f, '%S', 'SS');
  f := replace(f, '%f', 'US'); f := replace(f, '%z', 'TZHTZM'); f := replace(f, '%Z', 'TZ'); f := replace(f, '%p', 'AM');
  f := replace(f, '%b', 'Mon'); f := replace(f, '%B', 'FMMonth'); f := replace(f, '%a', 'Dy'); f := replace(f, '%A', 'FMDay');
  f := replace(f, '%j', 'DDD'); f := replace(f, '%W', 'IW'); f := replace(f, '%U', 'WW'); f := replace(f, '%u', 'ID');
  f := replace(f, '%w', 'D'); f := replace(f, '%e', 'FMDD'); f := replace(f, '%%', '%');
  RETURN f;
END $f$;

CREATE OR REPLACE FUNCTION public.strptime(s text, fmt text) RETURNS timestamptz LANGUAGE plpgsql IMMUTABLE AS $f$
BEGIN
  IF s IS NULL OR fmt IS NULL THEN RETURN NULL; END IF;
  RETURN to_timestamp(s, public.fl_fmt(fmt));
END $f$;
CREATE OR REPLACE FUNCTION public.try_strptime(s text, fmt text) RETURNS timestamptz LANGUAGE plpgsql IMMUTABLE AS $f$
BEGIN
  RETURN public.strptime(s, fmt);
EXCEPTION WHEN OTHERS THEN
  RETURN NULL;
END $f$;
CREATE OR REPLACE FUNCTION public.string_split(s text, sep text) RETURNS text[] LANGUAGE sql IMMUTABLE AS
  'SELECT string_to_array(s, sep)';
CREATE OR REPLACE FUNCTION public.strptime(s timestamptz, fmt text) RETURNS timestamptz LANGUAGE sql IMMUTABLE AS
  'SELECT s';
CREATE OR REPLACE FUNCTION public.strftime(t timestamptz, fmt text) RETURNS text LANGUAGE sql IMMUTABLE AS
  'SELECT to_char(t, public.fl_fmt(fmt))';
CREATE OR REPLACE FUNCTION public.strftime(t text, fmt text) RETURNS text LANGUAGE sql IMMUTABLE AS
  'SELECT to_char(t::timestamptz, public.fl_fmt(fmt))';

CREATE OR REPLACE FUNCTION public.fl_try_cast(v text, t anyelement) RETURNS anyelement LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE r t%TYPE;
BEGIN
  IF v IS NULL THEN RETURN NULL; END IF;
  EXECUTE format('SELECT %L::%s', v, pg_typeof(t)) INTO r;
  RETURN r;
EXCEPTION WHEN OTHERS THEN
  RETURN NULL;
END $f$;

CREATE OR REPLACE FUNCTION public.round(v double precision, d integer) RETURNS numeric LANGUAGE sql IMMUTABLE AS
  'SELECT round(v::numeric, d)';
CREATE OR REPLACE FUNCTION public.round(v real, d integer) RETURNS numeric LANGUAGE sql IMMUTABLE AS
  'SELECT round(v::numeric, d)';

CREATE OR REPLACE FUNCTION public.date_diff(p text, a timestamptz, b timestamptz) RETURNS bigint LANGUAGE sql
IMMUTABLE AS $f$
  SELECT CASE lower(regexp_replace(p, 's$', ''))
    WHEN 'year' THEN extract(year FROM b)::bigint - extract(year FROM a)::bigint
    WHEN 'quarter' THEN (extract(year FROM b)::bigint - extract(year FROM a)::bigint) * 4
                        + extract(quarter FROM b)::bigint - extract(quarter FROM a)::bigint
    WHEN 'month' THEN (extract(year FROM b)::bigint - extract(year FROM a)::bigint) * 12
                      + extract(month FROM b)::bigint - extract(month FROM a)::bigint
    WHEN 'week' THEN floor((b::date - a::date) / 7.0)::bigint
    WHEN 'day' THEN (b::date - a::date)::bigint
    WHEN 'hour' THEN floor(extract(epoch FROM date_trunc('hour', b) - date_trunc('hour', a)) / 3600)::bigint
    WHEN 'minute' THEN floor(extract(epoch FROM date_trunc('minute', b) - date_trunc('minute', a)) / 60)::bigint
    WHEN 'second' THEN floor(extract(epoch FROM date_trunc('second', b) - date_trunc('second', a)))::bigint
  END
$f$;
CREATE OR REPLACE FUNCTION public.date_diff(p text, a text, b text) RETURNS bigint LANGUAGE sql IMMUTABLE AS
  'SELECT public.date_diff(p, a::timestamptz, b::timestamptz)';
CREATE OR REPLACE FUNCTION public.datediff(p text, a timestamptz, b timestamptz) RETURNS bigint LANGUAGE sql
IMMUTABLE AS 'SELECT public.date_diff(p, a, b)';
CREATE OR REPLACE FUNCTION public.datediff(p text, a text, b text) RETURNS bigint LANGUAGE sql IMMUTABLE AS
  'SELECT public.date_diff(p, a::timestamptz, b::timestamptz)';

CREATE OR REPLACE FUNCTION public.epoch(t timestamptz) RETURNS double precision LANGUAGE sql IMMUTABLE AS
  'SELECT extract(epoch FROM t)::double precision';
CREATE OR REPLACE FUNCTION public.epoch(t interval) RETURNS double precision LANGUAGE sql IMMUTABLE AS
  'SELECT extract(epoch FROM t)::double precision';

CREATE OR REPLACE FUNCTION public.ifnull(a anycompatible, b anycompatible) RETURNS anycompatible LANGUAGE sql
IMMUTABLE AS 'SELECT coalesce(a, b)';
CREATE OR REPLACE FUNCTION public.fl_regexp_matches(s text, p text) RETURNS boolean LANGUAGE sql IMMUTABLE AS
  'SELECT s ~ p';
CREATE OR REPLACE FUNCTION public.regexp_extract(s text, p text, g integer DEFAULT 0) RETURNS text LANGUAGE sql
IMMUTABLE AS $f$
  SELECT coalesce(CASE WHEN g = 0 THEN (regexp_match(s, '(' || p || ')'))[1] ELSE (regexp_match(s, p))[g] END, '')
$f$;
CREATE OR REPLACE FUNCTION public.hash(v anyelement) RETURNS bigint LANGUAGE sql IMMUTABLE AS
  'SELECT hashtextextended(v::text, 0)';

CREATE OR REPLACE FUNCTION public.fl_median_final(a double precision[]) RETURNS double precision LANGUAGE sql
IMMUTABLE AS 'SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY x) FROM unnest(a) AS x';
CREATE OR REPLACE AGGREGATE public.median(double precision) (SFUNC = array_append, STYPE = double precision[],
  FINALFUNC = public.fl_median_final, INITCOND = '{}');

-- Frozen clock for the study (v8 oracle correction): every model that reads the current time sees the same instant in
-- the base build and in every replay. Must equal paper/dacomp.py FROZEN_NOW.
CREATE OR REPLACE FUNCTION public.fl_now() RETURNS timestamptz LANGUAGE sql IMMUTABLE AS $f$
  SELECT timestamptz '2026-11-09 00:00:00+00'
$f$;
