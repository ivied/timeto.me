import java.util.Properties

plugins {
    kotlin("android")
    id("com.android.application")
    id("org.jetbrains.kotlin.plugin.compose") version "2.4.20"
}

// A personal build of the fork: its own signing key and, optionally, its own
// application id so it installs next to the app from the store.
// Values come from the environment (CI) or from local.properties, never from git.
val personalProps = Properties().apply {
    val file = rootProject.file("local.properties")
    if (file.exists())
        file.inputStream().use { load(it) }
}

fun personalProp(name: String): String? =
    (System.getenv(name) ?: personalProps.getProperty(name))?.takeIf { it.isNotBlank() }

val personalKeystoreFile: String? = personalProp("TIMETO_KEYSTORE_FILE")
val personalAppIdSuffix: String? = personalProp("TIMETO_APP_ID_SUFFIX")

android {

    namespace = "me.timeto.app"
    compileSdk = 37

    defaultConfig {
        applicationId = "me.timeto.app"
        minSdk = 31
        targetSdk = 37
        versionCode = 629
        versionName = "2026.12.11"
        if (personalAppIdSuffix != null)
            applicationIdSuffix = personalAppIdSuffix
        // Set by the fork's GitHub Actions: the build number and where newer builds
        // are published. Without them the app does not look for updates.
        buildConfigField("int", "PERSONAL_BUILD", personalProp("TIMETO_BUILD_NUMBER") ?: "0")
        buildConfigField("String", "UPDATE_REPO", "\"${personalProp("TIMETO_UPDATE_REPO") ?: ""}\"")
    }

    signingConfigs {
        if (personalKeystoreFile != null) {
            create("personal") {
                storeFile = file(personalKeystoreFile)
                storePassword = personalProp("TIMETO_KEYSTORE_PASSWORD")
                keyAlias = personalProp("TIMETO_KEY_ALIAS")
                keyPassword = personalProp("TIMETO_KEY_PASSWORD") ?: personalProp("TIMETO_KEYSTORE_PASSWORD")
            }
        }
    }

    buildTypes {
        release {
            isMinifyEnabled = true
            isShrinkResources = true
            proguardFiles(getDefaultProguardFile("proguard-android-optimize.txt"))
            if (personalKeystoreFile != null)
                signingConfig = signingConfigs.getByName("personal")
        }
    }

    flavorDimensions += "type"
    productFlavors {
        create("base") { dimension = "type" }
        create("fdroid") { dimension = "type" }
    }

    applicationVariants.all {
        outputs.all {
            this as com.android.build.gradle.internal.api.BaseVariantOutputImpl
            outputFileName = "$name.apk"
        }
    }

    // https://github.com/Medvedev91/timeto.me/issues/84
    dependenciesInfo {
        includeInApk = false
        includeInBundle = false
    }

    // https://f-droid.org/en/docs/Reproducible_Builds/#png-crushcrunch
    packaging.resources { aaptOptions.cruncherEnabled = false }

    compileOptions.sourceCompatibility = JavaVersion.VERSION_25
    compileOptions.targetCompatibility = JavaVersion.VERSION_25

    buildFeatures.buildConfig = true
}

dependencies {
    implementation(project(":shared"))
    implementation("androidx.core:core:1.19.1")
    implementation("androidx.activity:activity-compose:1.13.0")
    implementation("androidx.compose.material:material:1.13.0")
    implementation("com.google.android.material:material:1.14.0")
    implementation("androidx.glance:glance-appwidget:1.2.0")
    // Server sync in the background.
    implementation("androidx.work:work-runtime-ktx:2.10.0")
}
