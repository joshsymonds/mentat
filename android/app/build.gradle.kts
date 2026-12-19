import java.net.URI
import java.security.MessageDigest
import java.util.zip.ZipFile

plugins {
    id("com.android.application")
    id("org.jetbrains.kotlin.android")
    id("org.jetbrains.kotlin.plugin.compose")
}

android {
    namespace = "gg.savecraft.mentat"
    compileSdk = 36
    buildToolsVersion = "36.0.0"

    defaultConfig {
        applicationId = "gg.savecraft.mentat"
        minSdk = 34
        targetSdk = 36
        versionCode = 1
        versionName = "1.0"
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
        buildConfigField(
            "String",
            "MENTAT_TOKEN_ENDPOINT",
            "\"https://ultraviolet.tail82223.ts.net:8485\"",
        )
    }

    buildFeatures {
        buildConfig = true
        compose = true
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    testOptions {
        unitTests.isIncludeAndroidResources = true
    }

    lint {
        // A lint error fails `gradle lintDebug`, in CI and locally. Warnings
        // do not fail the build but are printed, so they stay visible instead
        // of hiding in an HTML report nobody opens.
        abortOnError = true
        warningsAsErrors = false
        textReport = true
        htmlReport = false
    }
}

dependencies {
    implementation("androidx.activity:activity-compose:1.10.1")
    implementation("androidx.lifecycle:lifecycle-runtime-compose:2.9.0")
    implementation("androidx.lifecycle:lifecycle-service:2.9.0")
    implementation("io.livekit:livekit-android:2.32.0")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.10.2")
    implementation(platform("androidx.compose:compose-bom:2025.04.01"))

    androidTestImplementation("androidx.test:core-ktx:1.6.1")
    androidTestImplementation("androidx.test:rules:1.6.1")
    androidTestImplementation("androidx.test:runner:1.6.2")
    implementation("androidx.compose.material3:material3")
    implementation("androidx.compose.ui:ui")

    testImplementation("androidx.test:core:1.6.1")
    testImplementation("junit:junit:4.13.2")
    testImplementation("org.json:json:20240303")
    testImplementation("org.jetbrains.kotlinx:kotlinx-coroutines-test:1.10.2")
    testImplementation("org.robolectric:robolectric:4.14.1")
}

tasks.withType<org.jetbrains.kotlin.gradle.tasks.KotlinCompile>().configureEach {
    if (name.contains("UnitTest")) {
        compilerOptions.noJdk.set(false)
        compilerOptions.freeCompilerArgs.add("-Xadd-modules=jdk.httpserver")
    }
}

tasks.withType<org.gradle.api.tasks.testing.Test>().configureEach {
    jvmArgs("--add-modules", "jdk.httpserver")
    reports.html.required.set(false)
}

// Reuse the exact Android-compiled microWakeWord engine and its 16 kHz
// frontend. Both the release container and the selected native files are
// pinned. No code or resources from the Companion app itself are installed.
val wakeLibraries = layout.buildDirectory.dir("generated/wake/jniLibs")
val wakeRelease = "2026.11.1"
val wakeArchive = providers.environmentVariable("MENTAT_WAKE_APK").orElse(
    gradle.gradleUserHomeDir.resolve("caches/mentat/wake-$wakeRelease.apk").absolutePath,
)
val offlineWakeBuild = gradle.startParameter.isOffline
val prepareWakeEngine = tasks.register("prepareWakeEngine") {
    inputs.property("release", wakeRelease)
    outputs.dir(wakeLibraries)
    doLast {
        fun digest(file: File): String {
            val sha = MessageDigest.getInstance("SHA-256")
            file.inputStream().buffered().use { input ->
                val chunk = ByteArray(65536)
                while (true) {
                    val n = input.read(chunk)
                    if (n == -1) break
                    sha.update(chunk, 0, n)
                }
            }
            return sha.digest().joinToString("") { "%02x".format(it) }
        }
        val releaseHash = "28abf486cd489ae796c3b4072b2af42b3efdfd149cf82643e92f5ff7656e0215"
        val archive = File(wakeArchive.get())
        if (!archive.isFile) {
            check(!offlineWakeBuild && System.getenv("MENTAT_WAKE_APK") == null) {
                "Supply the pinned minimal Companion release via MENTAT_WAKE_APK or build once online"
            }
            archive.parentFile.mkdirs()
            val tmp = File.createTempFile("wake", ".apk", archive.parentFile)
            try {
                URI("https://github.com/home-assistant/android/releases/download/$wakeRelease/app-minimal-release.apk")
                    .toURL().openConnection().apply {
                        connectTimeout = 15000
                        readTimeout = 60000
                    }.getInputStream().use { input -> tmp.outputStream().use { input.copyTo(it) } }
                check(digest(tmp) == releaseHash) { "Unexpected microWakeWord release" }
                tmp.copyTo(archive, overwrite = true)
            } finally {
                tmp.delete()
            }
        }
        check(digest(archive) == releaseHash) { "Unexpected microWakeWord release" }
        val engines = mapOf(
            "arm64-v8a" to "bd65064a6ac1136498744a309c67f7666f6cdb525141f7005685cbac44805c44",
            "x86_64" to "416220bbea5cc4801ad7d0957d6c5d83b28121388bb4554ad131fa5bb754f1c1",
        )
        ZipFile(archive).use { zip ->
            for ((abi, hash) in engines) {
                val entry = "$abi/libmicrowakeword.so"
                val dest = wakeLibraries.get().file(entry).asFile
                dest.parentFile.mkdirs()
                zip.getInputStream(zip.getEntry("lib/$entry")).use { input ->
                    dest.outputStream().use { input.copyTo(it) }
                }
                check(digest(dest) == hash) { "Unexpected $abi engine" }
            }
        }
    }
}
android.sourceSets["main"].jniLibs.srcDir(wakeLibraries)
tasks.named("preBuild") { dependsOn(prepareWakeEngine) }
