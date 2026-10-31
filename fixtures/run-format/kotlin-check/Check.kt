// Recomputes, with the Acadus plugin's own Kotlin code, the parts of the fixtures that version 1 defined:
// the v1 inputs hash, the output hashes, and the formatted values. JsonSelector.kt and CsvSelector.kt are
// compiled unchanged from the plugin. The rest below is FingerprintService.inputsHash and outputHash with
// the IntelliJ virtual file system replaced by java.io (same logic, line for line).
import com.jetbrains.acadus.engine.CsvSelector
import com.jetbrains.acadus.engine.JsonSelector
import kotlinx.serialization.json.*
import java.io.File
import java.nio.file.FileSystems
import java.nio.file.Files
import java.nio.file.Paths
import java.security.MessageDigest
import java.util.Base64

fun sha256(data: ByteArray): String = MessageDigest.getInstance("SHA-256").digest(data).joinToString("") { "%02x".format(it) }
fun isGlob(path: String) = path.any { it == '*' || it == '?' || it == '[' }
val IGNORED = setOf(".git", ".hg", ".svn", "CVS", "_svn", "__pycache__", ".DS_Store", "vssver.scc", "vssver2.scc")
fun ignored(name: String) = name in IGNORED || name.endsWith(".pyc") || name.endsWith(".pyo") || name.endsWith(".rbc") || name.endsWith(".yarb") || name.endsWith("~")

fun strList(e: JsonElement?): List<String> = (e as? JsonArray)?.map { it.jsonPrimitive.content } ?: emptyList()

fun inputPaths(base: File, producer: JsonObject): List<String> {
    val inputs = strList(producer["inputs"]); val args = strList(producer["args"]); val script = producer["script"]!!.jsonPrimitive.content
    val (explicitPaths, globPatterns) = inputs.partition { !isGlob(it) }
    val allInputPaths = buildSet {
        addAll(explicitPaths)
        if (script !in inputs) add(script)
        for (arg in args) { if (!arg.startsWith("-") && File(base, arg).exists()) add(arg) }
    }.sorted().toMutableList()
    if (globPatterns.isNotEmpty()) {
        val matchers = globPatterns.map { FileSystems.getDefault().getPathMatcher("glob:$it") }
        val basePath = Paths.get(base.path)
        fun walk(dir: File) {
            for (f in dir.listFiles().orEmpty()) {
                if (ignored(f.name)) continue
                if (f.isDirectory) { if (!Files.isSymbolicLink(f.toPath())) walk(f) }
                else if (f.isFile) {
                    val rel = basePath.relativize(Paths.get(f.path))
                    if (matchers.any { it.matches(rel) }) allInputPaths.add(rel.toString())
                }
            }
        }
        walk(base)
        allInputPaths.sort()
    }
    return allInputPaths.distinct()
}

fun inputsHashV1(base: File, producer: JsonObject, envSignature: String): String {
    val digest = MessageDigest.getInstance("SHA-256")
    for (path in inputPaths(base, producer)) {
        val f = File(base.path, path)
        val hash = f.takeIf { it.isFile }?.let { "sha256:" + sha256(it.readBytes()) } ?: continue
        digest.update(path.toByteArray())
        digest.update(hash.toByteArray())
    }
    val args = strList(producer["args"])
    val env = (producer["env"] as? JsonObject)?.mapValues { it.value.jsonPrimitive.content } ?: emptyMap()
    if (args.isNotEmpty()) digest.update(args.joinToString("\u0000").toByteArray())
    if (env.isNotEmpty()) digest.update(env.entries.sortedBy { it.key }.joinToString("\u0000") { "${it.key}=${it.value}" }.toByteArray())
    digest.update(envSignature.toByteArray())
    return "sha256:" + digest.digest().joinToString("") { "%02x".format(it) }
}

fun extractValue(content: String, selector: String): String? = when {
    selector.startsWith("csv:") -> CsvSelector.extract(content, selector)
    else -> JsonSelector.extract(content, selector)
}

fun formattedValue(base: File, a: JsonObject): String? {
    val file = File(base, a["path"]!!.jsonPrimitive.content).takeIf { it.isFile } ?: return null
    val selector = (a["selector"] as? JsonPrimitive)?.contentOrNull ?: return null
    if (a["kind"]!!.jsonPrimitive.content != "value") return null
    val extracted = extractValue(String(file.readBytes(), Charsets.UTF_8), selector) ?: return null
    return JsonSelector.formatValue(extracted, (a["format"] as? JsonPrimitive)?.contentOrNull)
}

fun outputHash(base: File, a: JsonObject): String? {
    val file = File(base, a["path"]!!.jsonPrimitive.content).takeIf { it.isFile } ?: return null
    val selector = (a["selector"] as? JsonPrimitive)?.contentOrNull
    if (a["kind"]!!.jsonPrimitive.content == "value" && selector != null) {
        val f = formattedValue(base, a) ?: return null
        return "sha256:" + sha256(f.toByteArray())
    }
    return "sha256:" + sha256(file.readBytes())
}

var failures = 0
var checks = 0
fun check(what: String, expected: Any?, actual: Any?) {
    checks++
    if (expected != actual) { failures++; println("MISMATCH $what\n  fixture: $expected\n  kotlin:  $actual") }
}

fun main(args: Array<String>) {
    val dir = File(args[0])
    java.util.Locale.setDefault(java.util.Locale.ROOT)
    for (file in File(dir, "fingerprint").listFiles()!!.sortedBy { it.name }) {
        val case = Json.parseToJsonElement(file.readText()).jsonObject
        val tmp = Files.createTempDirectory("acadus-kotlin-check").toFile()
        for (d in strList(case["dirs"])) File(tmp, d).mkdirs()
        for ((name, spec) in case["files"]!!.jsonObject) {
            val f = File(tmp, name); f.parentFile.mkdirs()
            val o = spec.jsonObject
            f.writeBytes(if ("text" in o) o["text"]!!.jsonPrimitive.content.toByteArray() else Base64.getDecoder().decode(o["base64"]!!.jsonPrimitive.content))
        }
        val producer = case["producer"]!!.jsonObject
        val expect = case["expect"]!!.jsonObject
        val n = case["name"]!!.jsonPrimitive.content
        check("$n input_paths", strList(expect["input_paths"]), inputPaths(tmp, producer))
        check("$n inputs_hash_v1", expect["inputs_hash_v1"]!!.jsonPrimitive.content, inputsHashV1(tmp, producer, case["legacy_env_signature"]!!.jsonPrimitive.content))
        for (a in producer["artifacts"]!!.jsonArray) {
            val id = a.jsonObject["id"]!!.jsonPrimitive.content
            check("$n outputs_hash.$id", (expect["outputs_hash"]!!.jsonObject[id] as? JsonPrimitive)?.contentOrNull, outputHash(tmp, a.jsonObject))
            (expect["formatted_values"]!!.jsonObject[id])?.let { check("$n formatted_values.$id", (it as? JsonPrimitive)?.contentOrNull, formattedValue(tmp, a.jsonObject)) }
        }
        tmp.deleteRecursively()
    }
    for (c in Json.parseToJsonElement(File(dir, "values.json").readText()).jsonObject["cases"]!!.jsonArray) {
        val o = c.jsonObject
        if (o["unsupported"]?.jsonPrimitive?.booleanOrNull == true) continue  // Java formats these; the spec refuses them
        val extracted = extractValue(o["content"]!!.jsonPrimitive.content, o["selector"]!!.jsonPrimitive.content)
        val fmt = (o["format"] as? JsonPrimitive)?.contentOrNull
        val formatted = extracted?.let { JsonSelector.formatValue(it, fmt) }
        val n = o["name"]!!.jsonPrimitive.content
        check("values $n extracted", (o["extracted"] as? JsonPrimitive)?.contentOrNull, extracted)
        check("values $n expected", (o["expected"] as? JsonPrimitive)?.contentOrNull, formatted)
    }
    println("$checks checks, $failures mismatches")
    if (failures > 0) kotlin.system.exitProcess(1)
}
