#!/bin/sh
# Compiles the plugin's JsonSelector.kt and CsvSelector.kt with Check.kt and runs the checks against the fixtures.
# Needs a JDK and the jars named below (any Gradle 9 distribution ships them in its lib folder).
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
PLUGIN=${ACADUS_PLUGIN:-$HERE/../../../../acadus-plugin}
LIB=${GRADLE_LIB:-$(ls -d "$HOME"/.gradle/wrapper/dists/gradle-9.8.1-bin/*/gradle-9.8.1/lib | head -1)}
OUT=$(mktemp -d)
CP="$LIB/kotlin-stdlib-2.4.10.jar:$LIB/kotlinx-serialization-core-jvm-1.11.0.jar:$LIB/kotlinx-serialization-json-jvm-1.11.0.jar"
COMPILER="$LIB/kotlin-compiler-embeddable-2.4.10.jar:$LIB/kotlin-stdlib-2.4.10.jar:$LIB/kotlin-script-runtime-2.4.10.jar:$LIB/kotlin-reflect-2.4.10.jar:$LIB/kotlin-daemon-embeddable-2.4.10.jar:$LIB/kotlinx-coroutines-core-jvm-1.10.2.jar:$LIB/annotations-24.0.1.jar"
SRC=$PLUGIN/src/main/kotlin/com/jetbrains/acadus/engine
java -cp "$COMPILER" org.jetbrains.kotlin.cli.jvm.K2JVMCompiler -no-stdlib -no-reflect -cp "$CP" -d "$OUT" \
  "$SRC/JsonSelector.kt" "$SRC/CsvSelector.kt" "$HERE/Check.kt" 2>&1 | grep -v "^warning" || true
java -cp "$OUT:$CP" CheckKt "$HERE/.."
