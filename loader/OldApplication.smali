.class public Lamimo/dcc/DccApplication;
.super Landroid/app/Application;


# direct methods
.method static final constructor <clinit>()V
    .registers 1

    const-string v0, "stub"

    invoke-static {v0}, Ljava/lang/System;->loadLibrary(Ljava/lang/String;)V

    return-void
.end method

.method public constructor <init>()V
    .registers 1

    invoke-direct {p0}, Landroid/app/Application;-><init>()V

    return-void
.end method

.method public static final native initDcc()V
.end method
